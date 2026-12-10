#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""libretro-artwork-api - self-hosted local mirror of libretro-thumbnails,
serving box art / screenshots / title screens over a simple HTTP API.

Built for mister_turing_client (a MiSTer FPGA status HUD): the client
already caches whatever it fetches, so this only needs to answer "find me
this game's art" reasonably well and reasonably fast - not be a CDN.

Data layout expected under THUMBS_DIR (matches libretro-thumbnails' own
per-repo layout exactly - each subdirectory here is one of their repos,
cloned as-is, nothing renamed):

    THUMBS_DIR/
      Nintendo_-_Nintendo_Entertainment_System/
        Named_Boxarts/*.png
        Named_Snaps/*.png
        Named_Titles/*.png
        Named_Logos/*.png
      NEC_-_PC_Engine_-_TurboGrafx_16/
        ...

Usage:
    THUMBS_DIR=/data PORT=8478 python3 app.py

API:
    GET /artwork?system=<mister core_raw or system name>&game=<title>&type=boxart|snap|title|logo
        -> 200 image/png on match (X-Match-Method: exact|prefix|fuzzy), 404 {"error": ...} otherwise
    GET /health
        -> 200 {"status": "ok", "systems_loaded": [...]}
    GET /coverage
        -> 200 {"systems_loaded": [...], "mapped_not_cloned": [...],
                 "cloned_not_mapped": [...], "aliases_by_repo": {...},
                 "title_counts": {repo: {type_dir: N, ...}, ...}}
           SYSTEM_MAP/THUMBS_DIR gap report - see do_GET's comment.
    POST /reindex
        -> 200 {"status": "ok", "systems_loaded": [...], "titles_indexed": N, "elapsed_seconds": T}
           Rescans THUMBS_DIR - call this after `git clone`ing a new repo
           (or `git pull`ing an existing one) into it, no restart needed.
"""

import http.server
import json
import os
import random
import re
import socketserver
import sys
import time
import urllib.parse
from difflib import SequenceMatcher, get_close_matches

THUMBS_DIR = os.environ.get("THUMBS_DIR", "/data")
PORT = int(os.environ.get("PORT", "8478"))
FUZZY_CUTOFF = float(os.environ.get("FUZZY_CUTOFF", "0.72"))

TYPE_DIRS = {
    "boxart": "Named_Boxarts",
    "snap": "Named_Snaps",
    "title": "Named_Titles",
    "logo": "Named_Logos",
}

# MiSTer core_raw (lowercased) -> RetroArch playlist repo directory name.
#
# Only the entries below have actually been confirmed against the real
# libretro-thumbnails org (GET https://api.github.com/orgs/libretro-thumbnails/repos) -
# this is intentionally a SMALL, verified table rather than a guessed-at
# full mapping, after this exact project got burned more than once this
# session by confidently-guessed assumptions that turned out wrong (the
# ScreenScraper JSON envelope shape, the RA_ CORENAME-prefix assumption).
# Extend it by checking the real repo list first, not by pattern-guessing
# the "Publisher_-_System" naming convention, which isn't reliably regular
# across all 131 repos.
#
# A system missing here (or present here but not yet `git clone`d into
# THUMBS_DIR) just 404s cleanly - see do_GET's logging, which names exactly
# what came in unmapped, so gaps are easy to spot from actual usage.
SYSTEM_MAP = {
    "nes": "Nintendo_-_Nintendo_Entertainment_System",
    "tgfx16": "NEC_-_PC_Engine_-_TurboGrafx_16",
    "pcengine": "NEC_-_PC_Engine_-_TurboGrafx_16",
    "turbografx16": "NEC_-_PC_Engine_-_TurboGrafx_16",
    "snes": "Nintendo_-_Super_Nintendo_Entertainment_System",
    "genesis": "Sega_-_Mega_Drive_-_Genesis",
    "megadrive": "Sega_-_Mega_Drive_-_Genesis",
    "md": "Sega_-_Mega_Drive_-_Genesis",
    "atarilynx": "Atari_-_Lynx",
    "atarilynx2p": "Atari_-_Lynx",
    "neogeo": "SNK_-_Neo_Geo",
    "neo-geo": "SNK_-_Neo_Geo",
    "saturn": "Sega_-_Saturn",
    "psx": "Sony_-_PlayStation",
    "playstation": "Sony_-_PlayStation",
    "fds": "Nintendo_-_Family_Computer_Disk_System",
    "gameboy": "Nintendo_-_Game_Boy",
    "gb": "Nintendo_-_Game_Boy",
    "gba": "Nintendo_-_Game_Boy_Advance",
    "gameboyadvance": "Nintendo_-_Game_Boy_Advance",
    "gba2p": "Nintendo_-_Game_Boy_Advance",
    "n64": "Nintendo_-_Nintendo_64",
    "nintendo64": "Nintendo_-_Nintendo_64",
    "gg": "Sega_-_Game_Gear",
    "mastersystem": "Sega_-_Master_System_-_Mark_III",
    "sms": "Sega_-_Master_System_-_Mark_III",
    "megacd": "Sega_-_Mega-CD_-_Sega_CD",
    "segacd": "Sega_-_Mega-CD_-_Sega_CD",
    "gbc": "Nintendo_-_Game_Boy_Color",
    "gameboycolor": "Nintendo_-_Game_Boy_Color",
    "s32x": "Sega_-_32X",
    "wonderswan": "Bandai_-_WonderSwan",
    "wonderswancolor": "Bandai_-_WonderSwan_Color",
    "3do": "The_3DO_Company_-_3DO",
    # Same unreachable-but-cloned situation as SNK_-_Neo_Geo_CD below:
    # NEC_-_PC_Engine_CD_-_TurboGrafx-CD (MiSTer's TGFX16 core plays both
    # cartridge and CD-ROM² games under the same "tgfx16" core_raw),
    # Nintendo_-_Nintendo_64DD, and Sega_-_SG-1000 (likely played via the
    # Master System core, sharing "mastersystem"/"sms" - already mapped to
    # the Master System repo, so leaving SG-1000 unmapped rather than
    # wrongly routing all SMS art requests to the smaller SG-1000 set) all
    # have no MiSTer core_raw of their own to route through - left
    # deliberately unmapped rather than guessed at.
    #
    # SNK_-_Neo_Geo_CD has no MiSTer core_raw of its own to map from: the
    # NeoGeo core reports core_raw "neogeo" (see above) for both cartridge
    # and CD games alike, so there's no signal here to route a CD title to
    # this repo instead - it stays cloned-but-unreachable via this API
    # until/unless mister_status_server exposes something that tells the
    # two apart (e.g. the loaded image's extension).
    #
    # Verified repo name, not yet cloned locally - safe to leave mapped; it
    # simply 404s with a clear "no local data" message until cloned.
    "arcade": "MAME",
    "mame": "MAME",
}

_TAG_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_REGION_PRIORITY = ["usa", "world", "europe", "japan"]

_index = {}          # (repo_dir, type_dir) -> {"by_title": {norm: filename}, "titles": [norm, ...]}
_systems_loaded = []  # repo_dirs actually found under THUMBS_DIR at startup
_dropped_entries = []  # see _resolve_real_filename - entries indexed but excluded because
                        # neither they nor what they point at actually have image bytes

_PNG_MAGIC = b"\x89PNG"


def _resolve_real_filename(type_path: str, filename: str):
    """Some libretro-thumbnails entries are symlinks aliasing a canonical
    file under a different name (e.g. a "ZZZ-UNK-..." placeholder pointing
    at the real title). When the repo is cloned somewhere that doesn't
    materialize symlinks properly (confirmed on this NAS's checkout), the
    checkout leaves a small regular file whose CONTENT is just the link
    target's filename, instead of a real symlink or real image bytes -
    served as a handful of bytes of plain text under Content-Type:
    image/png otherwise, with no error anywhere until a client tries to
    decode it as an image.

    Detected by checking for the PNG magic header; when absent, the
    file's own content is tried as a sibling filename in the same
    directory (one level of indirection only, no chasing a chain of
    placeholders). Returns the filename that actually has real image
    bytes, or None if it can't be resolved - callers should exclude it
    from the index entirely rather than ever serve it."""
    path = os.path.join(type_path, filename)
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return None
    if head.startswith(_PNG_MAGIC):
        return filename

    try:
        with open(path, "rb") as f:
            target = f.read(300).decode("utf-8", "replace").strip()
    except OSError:
        return None
    # Only trust this as a sibling-filename alias if it actually looks like
    # one (a plausible bare filename, not some other kind of corrupt file).
    if not target or "/" in target or "\x00" in target or len(target) > 255:
        return None
    target_path = os.path.join(type_path, target)
    try:
        with open(target_path, "rb") as f:
            target_head = f.read(4)
    except OSError:
        return None
    return target if target_head.startswith(_PNG_MAGIC) else None


def normalize_title(name: str) -> str:
    """Strip the extension and every (region)/[hack-flag] style tag, collapse
    whitespace, lowercase. Used both to index real filenames and to match an
    incoming query title against them, so both sides go through this."""
    name = os.path.splitext(name)[0]
    name = _TAG_RE.sub("", name)
    name = re.sub(r"\s+", " ", name).strip().lower()
    return name


# Multi-letter roman numerals, mapped to digits so "II" and "2" compare equal.
# Single letters ("i", "v", "x") are already differentiators as themselves.
_ROMAN_NUMERALS = {
    "ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8",
    "ix": "9", "xi": "11", "xii": "12", "xiii": "13", "xiv": "14",
    "xv": "15", "xvi": "16",
}


def _differentiator_tokens(norm_title: str) -> set:
    """The words in a normalized title that usually distinguish entries in a
    series: single letters ("x" in "metal slug x"), numbers ("3" in
    "bonk 3") and roman numerals ("iv" in "adventure island iv", returned
    as "4"). Only whole words count, so "mix" is not read as containing
    "ix"; punctuation stuck to a word ("ii:", "iii!") is ignored.

    Used to keep whole-string fuzzy matching (SequenceMatcher, via
    get_close_matches - good at absorbing spacing/typo variance, e.g. the
    documented "Super Dodgeball" -> "Super Dodge Ball" case) from also
    accepting a *different* entry in the same series just because most of
    the title matches. Verified real failures this covers: "Metal Slug X"
    fuzzy-matching an entry with no "x" anywhere in it, and "Adventure
    Island IV" matching "Adventure Island II" - character-level similarity
    alone can't tell "same title, minor variance" apart from "different
    entry, mostly-shared name".

    A bare "-" is a separator, not a differentiator - counting it would
    treat "Metal Slug - Super Vehicle-001" as *having* one and break the
    prefix-match tier below for the plain "Metal Slug" query."""
    tokens = set()
    for word in norm_title.split():
        word = word.strip(".,:;!?'")
        if word in _ROMAN_NUMERALS:
            tokens.add(_ROMAN_NUMERALS[word])
        elif word.isdigit() or (len(word) == 1 and word.isalpha()):
            tokens.add(word)
    return tokens


def _prefix_match(norm: str, titles):
    """A real box-art title is very often the query *plus a subtitle*
    libretro-thumbnails includes and a game's short title doesn't ("Metal
    Slug X" -> "Metal Slug X - Super Vehicle-001", "Neo Turf Masters" ->
    "Neo Turf Masters _ Big Tournament Golf") - both real, verified cases
    where get_close_matches' whole-string character ratio undershoots
    FUZZY_CUTOFF simply because the real title is so much longer than the
    query, even though the query matches its start exactly. Checked before
    the fuzzy fallback, and restricted to a clean word boundary (the
    character right after the shared prefix must be a space) so "super" a
    prefix match on any title that just happens to overlap.

    Differentiator-checked the same way as the fuzzy path: a query with no
    differentiator of its own must match a candidate that *also* has none
    (so plain "Metal Slug" doesn't grab "Metal Slug X"'s file merely
    because it makes a valid prefix too), and a query that does name one
    must find a candidate sharing it. Ties (multiple valid prefix matches)
    resolve to the shortest title - the closest, most minimal superset of
    the query."""
    query_diff = _differentiator_tokens(norm)

    def _diff_ok(t):
        cand_diff = _differentiator_tokens(t)
        return bool(query_diff & cand_diff) if query_diff else not cand_diff

    candidates = [t for t in titles if t == norm or t.startswith(norm + " ")]
    good = [t for t in candidates if _diff_ok(t)]
    return min(good, key=len) if good else None


def _candidate_rank(filename: str):
    """Lower is better. Region match first (USA > World > Europe > Japan >
    unknown), then shortest filename as a tiebreaker - prefers a plain
    original release ("Foo (USA).png") over a same-region special edition
    ("Foo (USA, Europe) (Wii U Virtual Console).png"), which is common
    enough in this data to be worth the explicit tiebreak (seen firsthand:
    Bonk 3 has exactly this pair for PC Engine)."""
    lower = filename.lower()
    for i, r in enumerate(_REGION_PRIORITY):
        if r in lower:
            return (i, len(filename))
    return (len(_REGION_PRIORITY), len(filename))


def build_index():
    """Scan THUMBS_DIR and replace the live index. Safe to call again at any
    time (see do_POST's /reindex) even while GETs are being served
    concurrently on other threads: the new index is built entirely in a
    local dict first, and only swapped into the global via _index_ready()
    once complete - a single reference reassignment, atomic under the GIL,
    so a concurrent reader always sees either the complete old index or the
    complete new one, never a partially-rebuilt one."""
    global _systems_loaded
    index = {}
    loaded = []
    dropped = []
    if not os.path.isdir(THUMBS_DIR):
        print(f"[artwork-api] WARNING: THUMBS_DIR {THUMBS_DIR} does not exist", file=sys.stderr)
        _index_ready(index, loaded, dropped)
        return

    for repo_dir in sorted(os.listdir(THUMBS_DIR)):
        repo_path = os.path.join(THUMBS_DIR, repo_dir)
        if not os.path.isdir(repo_path):
            continue
        loaded.append(repo_dir)
        for media_type, type_dir in TYPE_DIRS.items():
            type_path = os.path.join(repo_path, type_dir)
            if not os.path.isdir(type_path):
                continue
            best = {}  # norm -> (filename, rank_tuple)
            for fname in os.listdir(type_path):
                if not fname.lower().endswith(".png"):
                    continue
                norm = normalize_title(fname)
                rank = _candidate_rank(fname)
                if norm not in best or rank < best[norm][1]:
                    best[norm] = (fname, rank)
            # Resolved here, once per winning candidate, rather than at
            # serve time - see _resolve_real_filename. A broken entry with
            # no usable target is dropped outright rather than left in the
            # index to be discovered later as a 200 response full of
            # garbage bytes.
            by_title = {}
            for norm, (fname, _rank) in best.items():
                resolved = _resolve_real_filename(type_path, fname)
                if resolved:
                    by_title[norm] = resolved
                else:
                    dropped.append(f"{repo_dir}/{type_dir}/{fname}")
            index[(repo_dir, type_dir)] = {"by_title": by_title, "titles": list(by_title.keys())}
            print(f"[artwork-api] indexed {repo_dir}/{type_dir}: {len(by_title)} titles")

    if dropped:
        print(f"[artwork-api] dropped {len(dropped)} unresolvable entries "
              f"(broken symlink placeholders - see /coverage)")
    _index_ready(index, loaded, dropped)


def _index_ready(index, loaded, dropped):
    global _index, _systems_loaded, _dropped_entries
    _index = index
    _systems_loaded = loaded
    _dropped_entries = dropped


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "libretro-artwork-api/1.0"

    def log_message(self, fmt, *args):
        print(f"[artwork-api] {self.address_string()} - {fmt % args}")

    def _respond_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/health":
            self._respond_json(200, {"status": "ok", "systems_loaded": _systems_loaded})
            return

        if parsed.path == "/coverage":
            # Makes SYSTEM_MAP/THUMBS_DIR gaps visible directly instead of
            # discovered one 404 at a time - the two ways this setup drifts
            # out of sync: a repo cloned into THUMBS_DIR with no core_raw
            # alias pointing to it yet (cloned_not_mapped - needs a
            # SYSTEM_MAP entry, see app.py's own comments on which systems
            # can't have one at all), and a SYSTEM_MAP alias pointing at a
            # repo not actually cloned yet (mapped_not_cloned - needs a
            # `git clone` + /reindex, or is deliberately left mapped ahead
            # of time, like "arcade"/"mame" -> MAME).
            mapped_repos = set(SYSTEM_MAP.values())
            cloned_repos = set(_systems_loaded)
            aliases_by_repo = {}
            for alias, repo in SYSTEM_MAP.items():
                aliases_by_repo.setdefault(repo, []).append(alias)
            title_counts = {}
            for (repo_dir, type_dir), data in _index.items():
                title_counts.setdefault(repo_dir, {})[type_dir] = len(data["titles"])
            self._respond_json(200, {
                "systems_loaded": sorted(cloned_repos),
                "mapped_not_cloned": sorted(mapped_repos - cloned_repos),
                "cloned_not_mapped": sorted(cloned_repos - mapped_repos),
                "aliases_by_repo": {r: sorted(a) for r, a in aliases_by_repo.items()},
                "title_counts": title_counts,
                # See _resolve_real_filename - entries that were on disk
                # but excluded because neither they nor what their content
                # pointed at actually had real image bytes.
                "dropped_unresolvable_count": len(_dropped_entries),
                "dropped_unresolvable_sample": _dropped_entries[:50],
            })
            return

        if parsed.path == "/random":
            # For a standalone slideshow-style client, not tied to any
            # particular game - picks a real, already-indexed file directly,
            # no title lookup involved. ?system= restricts to one or more
            # SYSTEM_MAP aliases (comma-separated, same vocabulary as
            # /artwork); omitted, any indexed repo is eligible. ?exclude_system=
            # removes one or more aliases' repos from the pool instead -
            # combinable with ?system= (excluded aliases just have to also
            # resolve, same validation), though the common cases are one or
            # the other: "everything except arcade" vs "only these systems".
            # ?type= defaults to boxart, same as /artwork - but also accepts
            # a comma-separated list ("boxart,snap") to pick randomly among
            # just those, or the literal "random" to pick among all of them
            # (shorthand for listing every TYPE_DIRS key).
            qs = urllib.parse.parse_qs(parsed.query)
            system_raw = (qs.get("system") or [""])[0].strip().lower()
            exclude_raw = (qs.get("exclude_system") or [""])[0].strip().lower()
            media_type_raw = (qs.get("type") or ["boxart"])[0].strip().lower()

            if media_type_raw == "random":
                requested_types = list(TYPE_DIRS.keys())
            else:
                requested_types = [t.strip() for t in media_type_raw.split(",") if t.strip()]

            unknown = [t for t in requested_types if t not in TYPE_DIRS]
            if not requested_types or unknown:
                bad = unknown or ["(empty)"]
                self._respond_json(400, {"error": f"unknown type(s) {bad}, use one or more of "
                                                   f"{list(TYPE_DIRS)} (comma-separated), or 'random'"})
                return

            # One-to-one today (TYPE_DIRS has no two keys sharing a
            # directory), so this reverse lookup is unambiguous - lets the
            # response report which of the requested types actually got
            # picked, same as the caller would already know for a single
            # ?type= but can't otherwise tell apart in list/random mode.
            type_dir_to_type = {TYPE_DIRS[t]: t for t in requested_types}

            def resolve_systems(raw, param_name):
                """Returns (set of repo_dirs, error_response or None)."""
                aliases = [s.strip() for s in raw.split(",") if s.strip()]
                unmapped = [s for s in aliases if s not in SYSTEM_MAP]
                if unmapped:
                    return None, {"error": f"unmapped {param_name} value(s): {unmapped}"}
                return {SYSTEM_MAP[s] for s in aliases}, None

            included_repos, err = resolve_systems(system_raw, "system")
            if err:
                self._respond_json(404, err)
                return
            excluded_repos, err = resolve_systems(exclude_raw, "exclude_system")
            if err:
                self._respond_json(404, err)
                return

            if included_repos:
                candidates = [(rd, td) for rd in included_repos - excluded_repos
                              for td in type_dir_to_type if (rd, td) in _index]
            else:
                candidates = [k for k in _index.keys()
                              if k[1] in type_dir_to_type and k[0] not in excluded_repos]
            candidates = [k for k in candidates if _index[k]["titles"]]

            if not candidates:
                self._respond_json(404, {"error": "no artwork indexed for that system/type"})
                return

            repo_dir, type_dir = random.choice(candidates)
            media_type = type_dir_to_type[type_dir]
            entry = _index[(repo_dir, type_dir)]
            title = random.choice(entry["titles"])
            filename = entry["by_title"][title]

            path = os.path.join(THUMBS_DIR, repo_dir, type_dir, filename)
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                self._respond_json(404, {"error": "picked file missing on disk", "path": path})
                return

            print(f"[artwork-api] /random {media_type} -> {repo_dir}/{filename}")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            # Same reasoning as /artwork's X-Match-Filename - lets a caller
            # see what it got without needing the server's own stdout log.
            # X-Type matters here specifically because list/random mode
            # means the caller may not already know which type it got.
            self.send_header("X-Type", media_type)
            self.send_header("X-System", repo_dir)
            self.send_header("X-Filename", urllib.parse.quote(filename))
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path != "/artwork":
            self._respond_json(404, {"error": "not found"})
            return

        qs = urllib.parse.parse_qs(parsed.query)
        system = (qs.get("system") or [""])[0].strip().lower()
        game = (qs.get("game") or [""])[0].strip()
        media_type = (qs.get("type") or ["boxart"])[0].strip().lower()

        if not system or not game:
            self._respond_json(400, {"error": "system and game query params are required"})
            return

        type_dir = TYPE_DIRS.get(media_type)
        if not type_dir:
            self._respond_json(400, {"error": f"unknown type '{media_type}', use one of {list(TYPE_DIRS)}"})
            return

        repo_dir = SYSTEM_MAP.get(system)
        if not repo_dir:
            print(f"[artwork-api] unmapped system: '{system}' (add it to SYSTEM_MAP in app.py)")
            self._respond_json(404, {"error": f"unmapped system: {system}"})
            return

        entry = _index.get((repo_dir, type_dir))
        if entry is None:
            self._respond_json(
                404,
                {"error": f"no local data for {repo_dir}/{type_dir} - clone that repo "
                          f"into {THUMBS_DIR} and POST /reindex"},
            )
            return

        norm = normalize_title(game)
        filename = entry["by_title"].get(norm)
        match_method = "exact"
        rejected_series_conflict = []

        if filename is None:
            prefix_hit = _prefix_match(norm, entry["titles"])
            if prefix_hit is not None:
                filename = entry["by_title"][prefix_hit]
                match_method = "prefix"

        if filename is None:
            query_diff = _differentiator_tokens(norm)
            for cand in get_close_matches(norm, entry["titles"], n=5, cutoff=FUZZY_CUTOFF):
                if query_diff and not (query_diff & _differentiator_tokens(cand)):
                    # The query names a specific series entry ("x", "3", ...)
                    # this candidate doesn't share anywhere - likely a
                    # different entry in the same series, not a fuzzy
                    # variant of this one. Try the next-best candidate
                    # instead of confidently serving the wrong game's art.
                    rejected_series_conflict.append(cand)
                    continue
                filename = entry["by_title"][cand]
                match_method = "fuzzy"
                break

        if filename is None:
            if rejected_series_conflict:
                # Distinct from a plain no-match: candidates existed and
                # cleared FUZZY_CUTOFF, but every one of them named a
                # different series entry than the query did - see
                # _differentiator_tokens(). Worth telling apart from "index
                # is empty" / "nothing was even close", since this case
                # means the *right* title probably isn't indexed at all
                # (not that the query or the cutoff needs tuning).
                print(f"[artwork-api] no match: {system}/{media_type} '{game}' - "
                      f"{len(rejected_series_conflict)} candidate(s) cleared the cutoff but named a "
                      f"different series entry: {rejected_series_conflict}")
            else:
                # Log the closest title regardless of cutoff (not just
                # whether one cleared FUZZY_CUTOFF) - previously a no-match
                # here left no trace at all, making it impossible to tell
                # "the query title was wildly different from anything on
                # file" (e.g. a raw MAME short-name reaching this instead of
                # a real title) apart from "it was close but just missed
                # the cutoff".
                closest = get_close_matches(norm, entry["titles"], n=1, cutoff=0.0)
                if closest:
                    ratio = SequenceMatcher(None, norm, closest[0]).ratio()
                    print(f"[artwork-api] no match: {system}/{media_type} '{game}' - "
                          f"closest on file: '{closest[0]}' (ratio {ratio:.2f}, cutoff {FUZZY_CUTOFF})")
                else:
                    print(f"[artwork-api] no match: {system}/{media_type} '{game}' - index is empty")
            self._respond_json(404, {"error": "no match", "system": repo_dir, "game": game})
            return

        path = os.path.join(THUMBS_DIR, repo_dir, type_dir, filename)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            self._respond_json(404, {"error": "matched file missing on disk", "path": path})
            return

        print(f"[artwork-api] {system}/{media_type} '{game}' -> '{filename}' ({match_method})")
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Match-Method", match_method)
        # Lets a caller (or a curl -I from wherever this API isn't
        # directly SSH-reachable from) see what actually matched without
        # needing the server's own stdout log - the difference between "the
        # right game, wrong media" and "the wrong game entirely" isn't
        # visible from the image bytes alone.
        self.send_header("X-Match-Filename", urllib.parse.quote(filename))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path != "/reindex":
            self._respond_json(404, {"error": "not found"})
            return

        # Same build_index() the startup path uses, run again on demand -
        # see build_index()'s docstring for why this is safe against
        # concurrent GETs (a full replacement dict, swapped in atomically,
        # never mutated in place).
        started = time.time()
        build_index()
        elapsed = time.time() - started
        titles = sum(len(v["titles"]) for v in _index.values())
        print(f"[artwork-api] reindexed: {len(_systems_loaded)} systems, "
              f"{titles} titles, {elapsed:.2f}s")
        self._respond_json(200, {
            "status": "ok",
            "systems_loaded": _systems_loaded,
            "titles_indexed": titles,
            "elapsed_seconds": round(elapsed, 2),
        })


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    build_index()
    if not _systems_loaded:
        print(f"[artwork-api] WARNING: no repos found under {THUMBS_DIR} - "
              f"every request will 404 until at least one is cloned there.")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[artwork-api] listening on 0.0.0.0:{PORT}, THUMBS_DIR={THUMBS_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
