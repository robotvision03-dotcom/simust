"""Score unlocks for Foundation playlists and later levels.

Rules:
- A new player starts with Foundation SF-30N unlocked. Everything else stays locked.
- An admin password can unlock a locked level. A passed level stays unlocked.
- All unlocks are AE-only (accuracy is recorded but does not gate).
- Foundation SF-30N → SF-60N → SF-110N → SF-180N → Entry: AE ≥ 65%.
- Entry and every later set: AE ≥ 70%.
- Every sub-level is played in order (C1/S0 → C2/S1 → … within each band).
  Passing the last set of a band opens the next band (Entry S1.T5 → Activated
  S0.T1, Activated S2.T5 → High Performance S0.T1, High Performance S3.T5 →
  Elite S0.T1, Elite S4.T5 → World Class S0.T1). World Class S4.T5 is the end.
  Booking does not open levels. Sub-level names: S0-T# → S0.T#, A-T# → S1.T#,
  A1.T# → S2.T#.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


def normalize_level_id(level_id: str) -> str:
    """Map legacy A-T / A1.T / S0-T theme ids to S1.T / S2.T / S0.T."""
    cid = str(level_id or "").strip()
    if not cid or "/" not in cid:
        return cid
    parts = cid.split("/")
    main, theme = parts[0], parts[1]
    rest = parts[2:]
    a0 = re.match(r"^(?:A0|S0)[-.]?T([1-5])$", theme, re.I)
    if a0:
        theme = f"S0.T{a0.group(1)}"
    else:
        a1 = re.match(r"^A1[.-]?T([1-5])$", theme, re.I)
        if a1:
            theme = f"S2.T{a1.group(1)}"
        else:
            legacy = re.match(r"^A[-.]?T([1-5])$", theme, re.I)
            if legacy:
                theme = f"S1.T{legacy.group(1)}"
    return "/".join([main, theme] + rest)


def _migrate_level_list(values: List[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in values or []:
        nid = normalize_level_id(str(raw or "").strip())
        if not nid or nid in seen:
            continue
        seen.add(nid)
        out.append(nid)
    return out

FOUNDATION_PLAYLISTS = ["SF-30N", "SF-60N", "SF-110N", "SF-180N"]
FOUNDATION_MATH_PLAYLISTS = []
FOUNDATION_COGNITIVE_PLAYLISTS = []
FOUNDATION_EXTRA_PLAYLISTS = []
FOUNDATION_ALL_PLAYLISTS = list(FOUNDATION_PLAYLISTS)
FOUNDATION_LEVEL = "L00-Foundation"
SESSION_MINUTES = 30
# Unlock / level-up is AE-only everywhere (ACC threshold unused = 0).
FOUNDATION_SCORE_ACC = 0.0
FOUNDATION_SCORE_AE = 65.0
SERIES_SCORE_ACC = 0.0
SERIES_SCORE_AE = 70.0


def slots_from_minutes(duration_minutes: int) -> int:
    try:
        mins = int(duration_minutes or 0)
    except (TypeError, ValueError):
        mins = 0
    return max(0, mins // SESSION_MINUTES)


def default_progress() -> Dict[str, Any]:
    return {
        "current_level": FOUNDATION_LEVEL,
        "current_playlist": "SF-30N",
        "unlocked_levels": [FOUNDATION_LEVEL],
        "unlocked_playlists": ["SF-30N"],
        "completed_levels": [],
        "passed_playlists": [],
        "eligible_levels": [],
        "manually_locked_levels": [],
        "manually_locked_playlists": [],
        "session_credits": 0,
        "challenge_results": {},
        "granted_reservation_ids": [],
    }


def ensure_progress(user: Dict[str, Any]) -> Dict[str, Any]:
    progress = user.setdefault("progress", default_progress())
    progress.setdefault("current_level", FOUNDATION_LEVEL)
    progress.setdefault("current_playlist", "SF-30N")
    progress.setdefault("unlocked_levels", [])
    progress.setdefault("unlocked_playlists", [])
    progress.setdefault("completed_levels", [])
    progress.setdefault("passed_playlists", [])
    progress.setdefault("eligible_levels", [])
    progress.setdefault("manually_locked_levels", [])
    progress.setdefault("manually_locked_playlists", [])
    progress.setdefault("level_lock_mode", "current")
    progress.setdefault("level_lock_hold_levels", [])
    progress.setdefault("level_lock_hold_playlists", [])
    progress.setdefault("level_lock_open_levels", [])
    progress.setdefault("level_lock_open_playlists", [])
    progress.setdefault("session_credits", 0)
    progress.setdefault("challenge_results", {})
    progress.setdefault("granted_reservation_ids", [])
    # Every account starts on Foundation 30N.
    # Later sets stay locked until a score or an admin unlock.
    levels = list(progress.get("unlocked_levels") or [])
    playlists = list(progress.get("unlocked_playlists") or [])
    if "SF-30N" not in playlists:
        playlists.insert(0, "SF-30N")
        progress["unlocked_playlists"] = playlists
    # COGFIT is not part of the level ladder. Drop leftover ids so a pass
    # cannot snap CURRENT back to Focus and then skip ahead.
    def _is_cogfit(value):
        text = str(value or "")
        return "Elders" in text or "COGFIT" in text.upper()

    levels = [lvl for lvl in levels if not _is_cogfit(lvl)]
    progress["unlocked_levels"] = levels
    if FOUNDATION_LEVEL not in levels:
        levels.append(FOUNDATION_LEVEL)
        progress["unlocked_levels"] = levels
    progress["unlocked_levels"] = _migrate_level_list(progress.get("unlocked_levels") or [])
    progress["completed_levels"] = [
        lvl for lvl in _migrate_level_list(progress.get("completed_levels") or [])
        if not _is_cogfit(lvl)
    ]
    progress["eligible_levels"] = [
        lvl for lvl in _migrate_level_list(progress.get("eligible_levels") or [])
        if not _is_cogfit(lvl)
    ]
    progress["manually_locked_levels"] = [
        lvl for lvl in _migrate_level_list(progress.get("manually_locked_levels") or [])
        if not _is_cogfit(lvl)
    ]
    progress["manually_locked_playlists"] = [
        str(name).strip()
        for name in (progress.get("manually_locked_playlists") or [])
        if str(name).strip()
    ]
    cur_raw = str(progress.get("current_level") or FOUNDATION_LEVEL)
    if _is_cogfit(cur_raw):
        cur_raw = FOUNDATION_LEVEL
    progress["current_level"] = normalize_level_id(cur_raw) or FOUNDATION_LEVEL
    results = dict(progress.get("challenge_results") or {})
    if results:
        migrated = {}
        for key, value in results.items():
            if _is_cogfit(key):
                continue
            migrated[normalize_level_id(str(key))] = value
        progress["challenge_results"] = migrated
    if not progress.get("current_level"):
        progress["current_level"] = FOUNDATION_LEVEL
    # Operator locks must stick across pulls / score opens.
    apply_manual_locks(progress)
    # Keep current_level inside the unlocked set (full sync needs ALL_LEVELS order).
    unlocked = {normalize_level_id(x) for x in (progress.get("unlocked_levels") or [])}
    unlocked.add(FOUNDATION_LEVEL)
    cur = normalize_level_id(str(progress.get("current_level") or FOUNDATION_LEVEL))
    if _is_cogfit(cur) or cur not in unlocked:
        progress["current_level"] = FOUNDATION_LEVEL
    if progress.get("current_level") == FOUNDATION_LEVEL:
        progress["current_playlist"] = highest_foundation_playlist(progress)
    return progress


def apply_manual_locks(progress: Dict[str, Any]) -> Dict[str, Any]:
    """Strip operator-locked sets/playlists out of the open lists."""
    locked_levels = {
        normalize_level_id(x)
        for x in (progress.get("manually_locked_levels") or [])
        if normalize_level_id(x)
    }
    locked_playlists = {
        str(name).strip()
        for name in (progress.get("manually_locked_playlists") or [])
        if str(name).strip()
    }
    if locked_levels:
        progress["unlocked_levels"] = [
            lvl
            for lvl in (progress.get("unlocked_levels") or [])
            if normalize_level_id(lvl) not in locked_levels
        ]
        progress["completed_levels"] = [
            lvl
            for lvl in (progress.get("completed_levels") or [])
            if normalize_level_id(lvl) not in locked_levels
        ]
        progress["eligible_levels"] = [
            lvl
            for lvl in (progress.get("eligible_levels") or [])
            if normalize_level_id(lvl) not in locked_levels
        ]
    if locked_playlists:
        progress["unlocked_playlists"] = [
            name
            for name in (progress.get("unlocked_playlists") or [])
            if str(name).strip() not in locked_playlists
        ]
        # SF-30N is the day-one floor — never leave a player with zero SF access.
        if "SF-30N" not in locked_playlists and "SF-30N" not in (
            progress.get("unlocked_playlists") or []
        ):
            playlists = list(progress.get("unlocked_playlists") or [])
            playlists.insert(0, "SF-30N")
            progress["unlocked_playlists"] = playlists
    return progress


LEVEL_LOCK_MODES = ("current", "lock_all", "unlock_all")
_LEVEL_LOCK_SNAPSHOT_KEYS = (
    "current_level",
    "current_playlist",
    "unlocked_levels",
    "unlocked_playlists",
    "completed_levels",
    "passed_playlists",
    "eligible_levels",
    "manually_locked_levels",
    "manually_locked_playlists",
)


def normalize_level_lock_mode(mode: Any) -> str:
    text = str(mode or "current").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "lock": "lock_all",
        "locked": "lock_all",
        "unlock": "unlock_all",
        "unlocked": "unlock_all",
        "keep": "current",
        "normal": "current",
    }
    text = aliases.get(text, text)
    return text if text in LEVEL_LOCK_MODES else "current"


def level_lock_mode_of(progress: Optional[Dict[str, Any]]) -> str:
    return normalize_level_lock_mode((progress or {}).get("level_lock_mode"))


def _copy_progress_value(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    return value


def snapshot_level_lock_state(progress: Dict[str, Any]) -> Dict[str, Any]:
    snap = {}
    for key in _LEVEL_LOCK_SNAPSHOT_KEYS:
        snap[key] = _copy_progress_value((progress or {}).get(key))
    return snap


def restore_level_lock_snapshot(progress: Dict[str, Any]) -> Dict[str, Any]:
    snap = (progress or {}).get("level_lock_snapshot")
    if not isinstance(snap, dict) or not snap:
        return progress
    for key in _LEVEL_LOCK_SNAPSHOT_KEYS:
        if key in snap:
            progress[key] = _copy_progress_value(snap.get(key))
    return progress


def _level_lock_holds(progress: Dict[str, Any]) -> Tuple[List[str], List[str], List[str], List[str]]:
    hold_levels = _migrate_level_list(progress.get("level_lock_hold_levels") or [])
    open_levels = _migrate_level_list(progress.get("level_lock_open_levels") or [])
    hold_playlists = [
        str(name).strip()
        for name in (progress.get("level_lock_hold_playlists") or [])
        if str(name).strip()
    ]
    open_playlists = [
        str(name).strip()
        for name in (progress.get("level_lock_open_playlists") or [])
        if str(name).strip()
    ]
    return hold_levels, hold_playlists, open_levels, open_playlists


def apply_level_lock_mode(
    progress: Dict[str, Any],
    mode: str,
    all_levels: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Switch Current / Lock all / Unlock all without losing the test unlock state."""
    progress = progress or {}
    want = normalize_level_lock_mode(mode)
    have = level_lock_mode_of(progress)
    if want != have:
        progress["level_lock_hold_levels"] = []
        progress["level_lock_hold_playlists"] = []
        progress["level_lock_open_levels"] = []
        progress["level_lock_open_playlists"] = []
    if want == "current":
        restore_level_lock_snapshot(progress)
        progress["level_lock_mode"] = "current"
        progress.pop("level_lock_snapshot", None)
        apply_manual_locks(progress)
        return progress
    if have == "current" or not isinstance(progress.get("level_lock_snapshot"), dict):
        progress["level_lock_snapshot"] = snapshot_level_lock_state(progress)
    else:
        restore_level_lock_snapshot(progress)
    progress["level_lock_mode"] = want
    if all_levels:
        progress["level_lock_series"] = [
            normalize_level_id(item)
            for item in all_levels
            if normalize_level_id(item)
        ]
    hold_levels, hold_playlists, open_levels, open_playlists = _level_lock_holds(progress)
    series = []
    for item in list(all_levels or progress.get("level_lock_series") or []) + list((progress.get("level_lock_snapshot") or {}).get("unlocked_levels") or []) + list(progress.get("manually_locked_levels") or []) + list(progress.get("unlocked_levels") or []):
        nid = normalize_level_id(item)
        if nid and nid != FOUNDATION_LEVEL and nid not in series:
            series.append(nid)
    if want == "lock_all":
        progress["manually_locked_levels"] = [lvl for lvl in series if lvl not in open_levels]
        progress["manually_locked_playlists"] = [
            name for name in FOUNDATION_ALL_PLAYLISTS if name not in open_playlists
        ]
        progress["unlocked_levels"] = [FOUNDATION_LEVEL] + [
            lvl for lvl in open_levels if lvl != FOUNDATION_LEVEL
        ]
        progress["unlocked_playlists"] = list(open_playlists)
        progress["eligible_levels"] = [
            lvl for lvl in (progress.get("eligible_levels") or []) if lvl in open_levels
        ]
    else:
        progress["manually_locked_levels"] = list(hold_levels)
        progress["manually_locked_playlists"] = list(hold_playlists)
        levels = [FOUNDATION_LEVEL]
        for lvl in series:
            if lvl not in levels:
                levels.append(lvl)
        progress["unlocked_levels"] = levels
        progress["unlocked_playlists"] = list(FOUNDATION_ALL_PLAYLISTS)
    apply_manual_locks(progress)
    return progress


def note_level_lock_override(
    progress: Dict[str, Any],
    *,
    level_id: str = "",
    playlist: str = "",
    locked: bool,
) -> None:
    """Keep a manual lock or unlock while Unlock all or Lock all is active."""
    mode = level_lock_mode_of(progress)
    if mode == "current":
        return
    nid = normalize_level_id(str(level_id or "").strip())
    name = str(playlist or "").strip()
    if mode == "unlock_all":
        if name:
            holds = [
                item
                for item in (progress.get("level_lock_hold_playlists") or [])
                if str(item).strip() != name
            ]
            if locked:
                holds.append(name)
            progress["level_lock_hold_playlists"] = holds
        elif nid and nid != FOUNDATION_LEVEL:
            holds = [
                item
                for item in _migrate_level_list(progress.get("level_lock_hold_levels") or [])
                if item != nid
            ]
            if locked:
                holds.append(nid)
            progress["level_lock_hold_levels"] = holds
        return
    if name:
        opens = [
            item
            for item in (progress.get("level_lock_open_playlists") or [])
            if str(item).strip() != name
        ]
        if not locked:
            opens.append(name)
        progress["level_lock_open_playlists"] = opens
    elif nid and nid != FOUNDATION_LEVEL:
        opens = [
            item
            for item in _migrate_level_list(progress.get("level_lock_open_levels") or [])
            if item != nid
        ]
        if not locked:
            opens.append(nid)
        progress["level_lock_open_levels"] = opens


def begin_score_on_real_progress(progress: Dict[str, Any]) -> str:
    """Score unlocks against the saved current state, not the bulk lock view."""
    mode = level_lock_mode_of(progress)
    if mode != "current":
        restore_level_lock_snapshot(progress)
    return mode


def finish_score_on_real_progress(
    progress: Dict[str, Any],
    mode: str,
    all_levels: Optional[List[str]] = None,
) -> Dict[str, Any]:
    mode = normalize_level_lock_mode(mode)
    if mode == "current":
        progress["level_lock_mode"] = "current"
        return progress
    progress["level_lock_snapshot"] = snapshot_level_lock_state(progress)
    return apply_level_lock_mode(progress, mode, all_levels)


def is_manually_locked(progress: Dict[str, Any], level_id: str = "", playlist: str = "") -> bool:
    level = normalize_level_id(str(level_id or "").strip())
    if level and level in {
        normalize_level_id(x) for x in (progress.get("manually_locked_levels") or [])
    }:
        return True
    name = str(playlist or "").strip()
    if name and name in {
        str(x).strip() for x in (progress.get("manually_locked_playlists") or [])
    }:
        return True
    return False


def mark_manual_lock(progress: Dict[str, Any], level_id: str = "", playlist: str = "") -> None:
    if playlist:
        name = str(playlist).strip()
        locked = list(progress.get("manually_locked_playlists") or [])
        if name and name not in locked:
            locked.append(name)
        progress["manually_locked_playlists"] = locked
    if level_id:
        nid = normalize_level_id(str(level_id).strip())
        locked = _migrate_level_list(progress.get("manually_locked_levels") or [])
        if nid and nid not in locked:
            locked.append(nid)
        progress["manually_locked_levels"] = locked
    apply_manual_locks(progress)


def clear_manual_lock(progress: Dict[str, Any], level_id: str = "", playlist: str = "") -> None:
    if playlist:
        name = str(playlist).strip()
        progress["manually_locked_playlists"] = [
            item
            for item in (progress.get("manually_locked_playlists") or [])
            if str(item).strip() != name
        ]
    if level_id:
        nid = normalize_level_id(str(level_id).strip())
        progress["manually_locked_levels"] = [
            item
            for item in _migrate_level_list(progress.get("manually_locked_levels") or [])
            if item != nid
        ]


def highest_foundation_playlist(progress: Dict[str, Any]) -> str:
    """The furthest Foundation set that is open. SF-30N if nothing later is open."""
    have = set(progress.get("unlocked_playlists") or [])
    latest = "SF-30N"
    for name in FOUNDATION_PLAYLISTS:
        if name in have:
            latest = name
    return latest


def next_foundation_playlist_after(subdirectory: str) -> Optional[str]:
    name = str(subdirectory or "").strip()
    if name not in FOUNDATION_PLAYLISTS:
        return None
    index = FOUNDATION_PLAYLISTS.index(name)
    if index + 1 < len(FOUNDATION_PLAYLISTS):
        return FOUNDATION_PLAYLISTS[index + 1]
    return None


def score_gate(level_id: str) -> Tuple[float, float]:
    """Return (accuracy, efficiency) thresholds for the level.

    Unlock is AE-only for every band (ACC threshold is 0).
    Foundation AE 65%; Entry and later AE 70%.
    """
    main = str(level_id or "").split("/")[0]
    if main == FOUNDATION_LEVEL:
        return FOUNDATION_SCORE_ACC, FOUNDATION_SCORE_AE
    return SERIES_SCORE_ACC, SERIES_SCORE_AE


def passes_score_gate(level_id: str, aac: float, ae: float) -> bool:
    """True when finals meet the unlock / level-up gate for this set."""
    th_acc, th_ae = score_gate(level_id)
    try:
        aac_v = float(aac or 0.0)
    except (TypeError, ValueError):
        aac_v = 0.0
    try:
        ae_v = float(ae or 0.0)
    except (TypeError, ValueError):
        ae_v = 0.0
    # AE-only when ACC threshold is 0 (all current bands).
    if float(th_acc) > 0:
        return aac_v >= float(th_acc) and ae_v >= float(th_ae)
    return ae_v >= float(th_ae)


def highest_unlocked_level(progress: Dict[str, Any], all_levels: List[str]) -> str:
    """Furthest open level in order — stop at the first hole in the chain.

    Foundation while only SF sets are open. If S2.T1 was stripped (manual lock /
    stale host lock) but S2.T2 is still listed, continue stays on S1.T5 rather
    than jumping over the locked set.
    """
    unlocked = {normalize_level_id(x) for x in (progress.get("unlocked_levels") or [])}
    locked = {
        normalize_level_id(x)
        for x in (progress.get("manually_locked_levels") or [])
        if normalize_level_id(x)
    }
    best = ""
    started = False
    for level_id in all_levels or []:
        nid = normalize_level_id(level_id)
        if not nid or nid == FOUNDATION_LEVEL:
            continue
        open_here = nid in unlocked and nid not in locked
        if open_here:
            best = nid
            started = True
            continue
        if started:
            break
    return best or FOUNDATION_LEVEL


def fill_unlocked_through(
    progress: Dict[str, Any],
    target_level: str,
    all_levels: List[str],
    *,
    clear_locks: bool = False,
) -> None:
    """Ensure every series set up to ``target_level`` is unlocked (no holes).

    Score-pass / Mode 2 use ``clear_locks=True`` so a sticky admin lock on
    S2.T4 cannot leave S2.T5 open while S2.T4 stays locked.
    """
    progress = progress or {}
    target = normalize_level_id(str(target_level or "").strip())
    if not target or target == FOUNDATION_LEVEL:
        levels = list(progress.get("unlocked_levels") or [])
        _unique_append(levels, FOUNDATION_LEVEL)
        progress["unlocked_levels"] = levels
        return
    levels = list(progress.get("unlocked_levels") or [])
    _unique_append(levels, FOUNDATION_LEVEL)
    for level_id in all_levels or []:
        nid = normalize_level_id(level_id)
        if not nid or nid == FOUNDATION_LEVEL:
            continue
        if clear_locks and is_manually_locked(progress, nid):
            clear_manual_lock(progress, level_id=nid)
        if not is_manually_locked(progress, nid):
            _unique_append(levels, nid)
        if nid == target:
            break
    progress["unlocked_levels"] = levels


def _series_level_ids(all_levels: List[str]) -> List[str]:
    return [
        nid
        for nid in (normalize_level_id(x) for x in (all_levels or []))
        if nid and nid != FOUNDATION_LEVEL
    ]


def furthest_reached_level(progress: Dict[str, Any], all_levels: List[str]) -> str:
    """Furthest series set that is unlocked or completed (may sit past a hole)."""
    progress = progress or {}
    unlocked = {normalize_level_id(x) for x in (progress.get("unlocked_levels") or [])}
    completed = {
        normalize_level_id(x)
        for x in (progress.get("completed_levels") or [])
        if normalize_level_id(x)
    }
    best = ""
    for nid in _series_level_ids(all_levels or []):
        if nid in unlocked or nid in completed:
            best = nid
    return best or FOUNDATION_LEVEL


def _band_prefix(level_id: str) -> str:
    """Main band id only (e.g. L03-HighPerformance)."""
    nid = normalize_level_id(level_id)
    if not nid or "/" not in nid:
        return nid
    return nid.split("/", 1)[0]


def heal_unlock_gaps(
    progress: Dict[str, Any],
    all_levels: List[str],
    *,
    clear_locks: bool = False,
) -> List[str]:
    """Fill unlock holes within each band only; return healed level ids.

    Never spans Foundation→Elite just because a later C4 set was opened.
    Within one band (e.g. High Performance), fill S0→S3 holes between the
    earliest and furthest reached set of that band. Admin sticky locks stay
    locked unless ``clear_locks=True`` (earned score-pass / Mode 2).
    """
    progress = progress or {}
    series = _series_level_ids(all_levels or [])
    if not series:
        return []
    unlocked = {normalize_level_id(x) for x in (progress.get("unlocked_levels") or [])}
    completed = {
        normalize_level_id(x)
        for x in (progress.get("completed_levels") or [])
        if normalize_level_id(x)
    }
    locked = {
        normalize_level_id(x)
        for x in (progress.get("manually_locked_levels") or [])
        if normalize_level_id(x)
    }
    by_band: Dict[str, List[int]] = {}
    for idx, nid in enumerate(series):
        if nid in unlocked or nid in completed:
            by_band.setdefault(_band_prefix(nid), []).append(idx)
    if not by_band:
        return []
    levels = list(progress.get("unlocked_levels") or [])
    _unique_append(levels, FOUNDATION_LEVEL)
    healed: List[str] = []
    for idxs in by_band.values():
        lo, hi = min(idxs), max(idxs)
        for idx in range(lo, hi + 1):
            nid = series[idx]
            if nid in locked and not clear_locks:
                continue
            was_hole = nid in locked or nid not in unlocked
            if nid in locked and clear_locks:
                clear_manual_lock(progress, level_id=nid)
            if nid not in {normalize_level_id(x) for x in levels}:
                levels.append(nid)
            if was_hole:
                healed.append(nid)
    progress["unlocked_levels"] = levels
    return healed


def next_playable_level(progress: Dict[str, Any], all_levels: List[str]) -> str:
    """Where booked/Mode 2 play should resume.

    Walk Entry→World Class in order. Resume at the first incomplete set inside
    the continuous unlocked/completed prefix. A hole (locked or never opened)
    stops the walk — sparse Elite/WC unlocks cannot skip unfinished C1 work.
    """
    progress = progress or {}
    unlocked = {normalize_level_id(x) for x in (progress.get("unlocked_levels") or [])}
    locked = {
        normalize_level_id(x)
        for x in (progress.get("manually_locked_levels") or [])
        if normalize_level_id(x)
    }
    completed = {
        normalize_level_id(x)
        for x in (progress.get("completed_levels") or [])
        if normalize_level_id(x)
    }
    series = _series_level_ids(all_levels or [])
    if not series:
        return FOUNDATION_LEVEL

    last_in_prefix = -1
    for idx, nid in enumerate(series):
        open_here = (nid in unlocked and nid not in locked) or nid in completed
        if not open_here:
            break
        last_in_prefix = idx
        if nid not in completed:
            return nid

    if last_in_prefix < 0:
        return FOUNDATION_LEVEL

    # Continuous prefix fully completed — point at the next set to unlock.
    nxt = last_in_prefix + 1
    if nxt < len(series):
        return series[nxt]
    return series[last_in_prefix]


def sync_current_development_level(progress: Dict[str, Any], all_levels: List[str]) -> Dict[str, Any]:
    """CURRENT DEVELOPMENT LEVEL = next set to play (and Foundation playlist).

    Call after every unlock / final save so My SIMUST and operator always show
    where the player continues next time (like a game save checkpoint).
    """
    progress = progress or default_progress()
    progress.setdefault("manually_locked_levels", [])
    progress.setdefault("manually_locked_playlists", [])
    apply_manual_locks(progress)
    # Fill accidental unlock gaps only; admin sticky locks stay locked.
    heal_unlock_gaps(progress, all_levels or [])
    apply_manual_locks(progress)
    level = next_playable_level(progress, all_levels or [])
    progress["current_level"] = level
    if level == FOUNDATION_LEVEL:
        playlist = highest_foundation_playlist(progress)
        progress["current_playlist"] = playlist
    else:
        # Leave Foundation — clear SF stamp so operator / My SIMUST show the series set.
        progress["current_playlist"] = ""
    return progress


def next_foundation_playlist(unlocked_playlists: List[str]) -> Optional[str]:
    have = set(unlocked_playlists or [])
    for name in FOUNDATION_PLAYLISTS:
        if name not in have:
            return name
    return None


def _unique_append(seq: List[str], value: str) -> bool:
    if not value or value in seq:
        return False
    seq.append(value)
    return True


def peek_next_unlock_target(progress: Dict[str, Any], all_levels: List[str]) -> Optional[Tuple[str, str]]:
    """
    Return ("playlist", SF-xx) or ("level", level_id) for the next payable unlock,
    or None if waiting on score eligibility.
    """
    playlists = list(progress.get("unlocked_playlists") or [])
    nxt_sf = next_foundation_playlist(playlists)
    if nxt_sf:
        return ("playlist", nxt_sf)

    unlocked = list(progress.get("unlocked_levels") or [])
    eligible = list(progress.get("eligible_levels") or [])
    for level_id in eligible:
        if level_id not in unlocked:
            return ("level", level_id)

    # If Foundation SF-180N is done and Entry is eligible but list empty, derive from ALL_LEVELS.
    if "SF-180N" in playlists:
        try:
            idx = all_levels.index(FOUNDATION_LEVEL)
            entry = all_levels[idx + 1] if idx + 1 < len(all_levels) else None
        except ValueError:
            entry = None
        if entry and entry not in unlocked and entry in eligible:
            return ("level", entry)
    return None


def unlock_one_with_credit(progress: Dict[str, Any], all_levels: List[str]) -> Optional[str]:
    """Booking credits do not open levels. Scores and the admin password do."""
    return None


def consume_credits(progress: Dict[str, Any], all_levels: List[str]) -> List[str]:
    """Spend as many credits as possible on next unlocks. Returns labels unlocked now."""
    opened: List[str] = []
    while int(progress.get("session_credits") or 0) > 0:
        label = unlock_one_with_credit(progress, all_levels)
        if not label:
            break
        opened.append(label)
    return opened


def grant_reservation_credits(
    users: Dict[str, Any],
    player_id: str,
    duration_minutes: int,
    reservation_id: str,
    all_levels: List[str],
) -> Dict[str, Any]:
    """
    Idempotently grant session credits from a paid/waived reservation and unlock.
    Returns {credits_added, unlocked_now, session_credits, unlocked_playlists, unlocked_levels}.
    """
    empty = {
        "credits_added": 0,
        "unlocked_now": [],
        "session_credits": 0,
        "unlocked_playlists": [],
        "unlocked_levels": [],
    }
    if not player_id or player_id not in users:
        return empty
    user = users[player_id]
    progress = ensure_progress(user)
    granted = list(progress.get("granted_reservation_ids") or [])
    rid = str(reservation_id or "").strip()
    if rid and rid in granted:
        return {
            "credits_added": 0,
            "unlocked_now": [],
            "session_credits": int(progress.get("session_credits") or 0),
            "unlocked_playlists": list(progress.get("unlocked_playlists") or []),
            "unlocked_levels": list(progress.get("unlocked_levels") or []),
        }
    slots = slots_from_minutes(duration_minutes)
    if slots <= 0:
        return empty
    progress["session_credits"] = int(progress.get("session_credits") or 0) + slots
    if rid:
        granted.append(rid)
        progress["granted_reservation_ids"] = granted[-200:]
    unlocked_now = consume_credits(progress, all_levels)
    user["progress"] = progress
    return {
        "credits_added": slots,
        "unlocked_now": unlocked_now,
        "session_credits": int(progress.get("session_credits") or 0),
        "unlocked_playlists": list(progress.get("unlocked_playlists") or []),
        "unlocked_levels": list(progress.get("unlocked_levels") or []),
    }


def mark_score_eligible(
    progress: Dict[str, Any],
    level_played: str,
    next_level: Optional[str],
    all_levels: List[str],
) -> List[str]:
    """After a passing score, mark next level eligible and spend pending credits."""
    if next_level:
        eligible = list(progress.get("eligible_levels") or [])
        _unique_append(eligible, next_level)
        progress["eligible_levels"] = eligible
    return consume_credits(progress, all_levels)


def can_play(
    progress: Dict[str, Any],
    level_id: str,
    subdirectory: Optional[str] = None,
) -> Tuple[bool, str]:
    """Return (ok, reason) for starting a session."""
    progress = progress or {}
    unlocked_levels = list(progress.get("unlocked_levels") or [])
    unlocked_playlists = list(progress.get("unlocked_playlists") or [])
    sub = (subdirectory or "").strip()
    if is_manually_locked(progress, level_id, sub):
        return False, f"{level_id}{('/' + sub) if sub else ''} is locked by an operator"
    if level_id == FOUNDATION_LEVEL:
        sub = (subdirectory or "").strip()
        if not sub:
            return False, "Select a Foundation playlist (SF-30N, SF-60N, SF-110N, or SF-180N)"
        if sub not in unlocked_playlists:
            return False, f"{sub} is locked until the previous set is passed, or an admin unlocks it"
        return True, ""
    want = normalize_level_id(level_id)
    unlocked = {normalize_level_id(x) for x in unlocked_levels}
    if want not in unlocked:
        return False, f"{level_id} is locked until the previous set is passed, or an admin unlocks it"
    return True, ""


def merge_progress(local_progress: Optional[Dict[str, Any]], remote_progress: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Union unlock / eligibility fields from two progress blobs.

    Operator manual locks are also unioned, then stripped from open sets so a
    host pull cannot re-open a level the lab just locked.
    """
    dst = dict(local_progress or default_progress())
    src = remote_progress or {}
    if not src:
        apply_manual_locks(dst)
        return dst
    for key in (
        "unlocked_playlists",
        "unlocked_levels",
        "eligible_levels",
        "completed_levels",
        "granted_reservation_ids",
        "manually_locked_levels",
        "manually_locked_playlists",
    ):
        merged = []
        for value in list(dst.get(key) or []) + list(src.get(key) or []):
            if value and value not in merged:
                merged.append(value)
        if key in ("unlocked_levels", "eligible_levels", "completed_levels", "manually_locked_levels"):
            merged = _migrate_level_list(merged)
        dst[key] = merged
    local_depth = len(dst.get("unlocked_playlists") or []) + len(dst.get("unlocked_levels") or [])
    remote_depth = len(src.get("unlocked_playlists") or []) + len(src.get("unlocked_levels") or [])
    # Keep remaining credits from the more advanced side to avoid double-spending after sync.
    if remote_depth > local_depth:
        dst["session_credits"] = int(src.get("session_credits") or 0)
    elif remote_depth < local_depth:
        dst["session_credits"] = int(dst.get("session_credits") or 0)
    else:
        dst["session_credits"] = max(
            int(dst.get("session_credits") or 0), int(src.get("session_credits") or 0)
        )
    results = dict(dst.get("challenge_results") or {})
    results.update(src.get("challenge_results") or {})
    dst["challenge_results"] = results
    # Lab earned opens beat a stale host lock: if the lab has a set unlocked and
    # did not lock it, do not re-lock it from the host (that stripped S2.T1 and
    # made continue jump to S2.T2).
    local_unlocked = {
        normalize_level_id(x) for x in (local_progress or {}).get("unlocked_levels") or []
    }
    local_locked = {
        normalize_level_id(x)
        for x in (local_progress or {}).get("manually_locked_levels") or []
        if normalize_level_id(x)
    }
    dst["manually_locked_levels"] = [
        lvl
        for lvl in (dst.get("manually_locked_levels") or [])
        if not (
            normalize_level_id(lvl) in local_unlocked
            and normalize_level_id(lvl) not in local_locked
        )
    ]
    local_playlists = {
        str(name).strip()
        for name in (local_progress or {}).get("unlocked_playlists") or []
        if str(name).strip()
    }
    local_locked_playlists = {
        str(name).strip()
        for name in (local_progress or {}).get("manually_locked_playlists") or []
        if str(name).strip()
    }
    dst["manually_locked_playlists"] = [
        name
        for name in (dst.get("manually_locked_playlists") or [])
        if not (
            str(name).strip() in local_playlists
            and str(name).strip() not in local_locked_playlists
        )
    ]
    for key in (
        "level_lock_mode",
        "level_lock_snapshot",
        "level_lock_hold_levels",
        "level_lock_hold_playlists",
        "level_lock_open_levels",
        "level_lock_open_playlists",
    ):
        if key in (local_progress or {}):
            dst[key] = _copy_progress_value((local_progress or {}).get(key))
        elif key in src:
            dst[key] = _copy_progress_value(src.get(key))
    if level_lock_mode_of(dst) != "current":
        stored = list(dst.get("level_lock_series") or [])
        apply_level_lock_mode(dst, level_lock_mode_of(dst), stored or None)
    apply_manual_locks(dst)
    # Prefer lab current when locks removed a remote "highest" set.
    if src.get("current_level") and not is_manually_locked(dst, str(src.get("current_level") or "")):
        remote_cur = normalize_level_id(str(src.get("current_level") or ""))
        unlocked = {normalize_level_id(x) for x in (dst.get("unlocked_levels") or [])}
        if remote_cur in unlocked:
            dst["current_level"] = remote_cur
    return dst


def apply_lab_progress(
    existing: Optional[Dict[str, Any]],
    incoming: Optional[Dict[str, Any]],
    all_levels: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Apply lab operator unlock/lock as the source of truth for open sets.

    Union-merge cannot remove a locked level on the public host. Lab pushes after
    manual lock/unlock therefore replace unlocked / completed lists, then stamp
    CURRENT DEVELOPMENT LEVEL to the highest unlocked set.
    """
    dst = dict(default_progress())
    dst.update(existing or {})
    src = incoming or {}
    if not src:
        return sync_current_development_level(dst, all_levels or [])
    for key in (
        "unlocked_playlists",
        "unlocked_levels",
        "eligible_levels",
        "completed_levels",
        "passed_playlists",
        "manually_locked_levels",
        "manually_locked_playlists",
    ):
        if key in src:
            values = list(src.get(key) or [])
            if key in (
                "unlocked_levels",
                "eligible_levels",
                "completed_levels",
                "manually_locked_levels",
            ):
                values = _migrate_level_list(values)
            dst[key] = values
    if "current_playlist" in src:
        dst["current_playlist"] = str(src.get("current_playlist") or "")
    if "session_credits" in src:
        try:
            dst["session_credits"] = int(src.get("session_credits") or 0)
        except (TypeError, ValueError):
            dst["session_credits"] = 0
    granted: List[str] = []
    for value in list(dst.get("granted_reservation_ids") or []) + list(
        src.get("granted_reservation_ids") or []
    ):
        if value and value not in granted:
            granted.append(value)
    dst["granted_reservation_ids"] = granted
    results = dict(dst.get("challenge_results") or {})
    results.update(src.get("challenge_results") or {})
    dst["challenge_results"] = results
    for key in (
        "level_lock_mode",
        "level_lock_snapshot",
        "level_lock_hold_levels",
        "level_lock_hold_playlists",
        "level_lock_open_levels",
        "level_lock_open_playlists",
    ):
        if key in src:
            dst[key] = _copy_progress_value(src.get(key))
    if level_lock_mode_of(dst) != "current":
        apply_level_lock_mode(dst, level_lock_mode_of(dst), all_levels or [])
    # Always recompute CURRENT DEVELOPMENT LEVEL from the open sets.
    return sync_current_development_level(dst, all_levels or [])


def sync_unlocks_from_reservations(
    users: Dict[str, Any],
    reservations: List[Dict[str, Any]],
    all_levels: List[str],
) -> int:
    """Grant credits for every paid/waived/lab booking not yet applied. Returns unlocks count."""
    opened = 0
    for item in reservations or []:
        status = str((item or {}).get("payment_status") or "").strip().lower()
        if status not in ("paid", "admin_waived", "lab"):
            continue
        player_id = str((item or {}).get("player_id") or "").strip()
        if not player_id:
            continue
        duration = (item or {}).get("duration_minutes")
        if duration is None:
            try:
                start = (item or {}).get("start") or ""
                end = (item or {}).get("end") or ""
                # ISO durations without importing datetime here — minutes from reservation field preferred
                from datetime import datetime as _dt

                s = _dt.fromisoformat(str(start).replace("Z", "+00:00").split("+")[0])
                e = _dt.fromisoformat(str(end).replace("Z", "+00:00").split("+")[0])
                duration = int((e - s).total_seconds() // 60)
            except Exception:
                duration = SESSION_MINUTES
        result = grant_reservation_credits(
            users,
            player_id,
            int(duration or 0),
            str((item or {}).get("id") or ""),
            all_levels,
        )
        opened += len(result.get("unlocked_now") or [])
    return opened


def public_progress_view(progress: Dict[str, Any], all_levels: List[str]) -> Dict[str, Any]:
    progress = sync_current_development_level(
        dict(progress or default_progress()), all_levels or []
    )
    nxt = peek_next_unlock_target(progress, all_levels)
    return {
        "current_level": progress.get("current_level") or FOUNDATION_LEVEL,
        "current_playlist": progress.get("current_playlist") or "",
        "unlocked_levels": list(progress.get("unlocked_levels") or []),
        "unlocked_playlists": list(progress.get("unlocked_playlists") or []),
        "completed_levels": list(progress.get("completed_levels") or []),
        "eligible_levels": list(progress.get("eligible_levels") or []),
        "session_credits": int(progress.get("session_credits") or 0),
        "next_unlock": (
            {"kind": nxt[0], "id": nxt[1]} if nxt else None
        ),
        "foundation_playlists": list(FOUNDATION_ALL_PLAYLISTS),
    }
