"""Finds better metadata for the songs on the iPod from MusicBrainz, and turns what you accept into a manifest for `ipodctl retag`.

Two kinds of proposal:
  album  an album with songs that lack a track number, year or album artist: its MusicBrainz release is
         found, each song is matched to a track of it, and the missing numbers are proposed.
  loose  songs with no album: the recording is found from "Artist - Title", its release is chosen, and
         songs of the same release become one album.

Either may also carry a genre: the language Apple's store files the album under (see `apple_album`), which
MusicBrainz almost never knows. An album that needs nothing from MusicBrainz can be proposed for that alone.

Nothing is written here. A proposal is a list of values per song; `ipodctl retag` does the writing.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import subprocess
import urllib.parse
from collections import Counter, defaultdict

import enrich

REVIEW = enrich.HOME / "meta-review.json"
DECISIONS = enrich.HOME / "meta-decisions.json"
ROOT = "https://musicbrainz.org/ws/2/"
ARTISTS = enrich.HOME / "artists.json"  # what was found about each artist; only on this Mac, an iPod has no place for it
PICTURES = enrich.HOME / "artist-art"

# What an accepted proposal may change, as the page offers it. The values are `ipodctl retag` fields.
GROUPS = {"tracks": ["track", "tracks", "disc", "discs"], "year": ["year"], "albumartist": ["albumartist"],
          "album": ["album"], "title": ["title"], "artist": ["artist"], "genre": ["genre"]}
# What is ticked at first. An existing album keeps its name, its titles and its artists unless asked. A proposal
# with a genre says for itself whether the genre is ticked (its "default"): only when it replaces no language.
DEFAULT = {"album": ["tracks", "year", "albumartist"], "loose": [g for g in GROUPS if g != "genre"]}


def mb(path: str, **params):
    return enrich.fetch(ROOT + path + "?" + urllib.parse.urlencode({**params, "fmt": "json"}), mb=True)


_PLAIN = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"'})


def clean(text: str) -> str:
    """MusicBrainz writes typographic hyphens and quotes; the songs on the iPod use plain ones, so keep those."""
    return (text or "").translate(_PLAIN)


def credit(parts) -> str:
    return clean("".join(p.get("name", "") + p.get("joinphrase", "") for p in parts or []).strip())


def year_of(date) -> int:
    return int(date[:4]) if date and date[:4].isdigit() else 0


def songs_of(dump: dict) -> list:
    return [{"id": t["uniqueID"], "title": t.get("title") or "", "artist": t.get("artist") or "",
             "album": t.get("album") or "", "albumartist": t.get("albumArtist") or "",
             "track": t.get("trackNumber") or 0, "tracks": t.get("totalTracks") or 0,
             "disc": t.get("discNumber") or 0, "discs": t.get("totalDiscs") or 0,
             "year": t.get("year") or 0, "seconds": t.get("durationSeconds") or 0, "genre": t.get("genre") or ""} for t in dump["tracks"]]


def level(score: float) -> str:
    return "high" if score >= 0.85 else "medium" if score >= 0.7 else "low"


def release_tracks(release: dict) -> list:
    media = release.get("media") or []
    tracks = []
    for medium in media:
        for t in medium.get("tracks") or []:
            recording = t.get("recording") or {}
            tracks.append({"title": clean(t.get("title") or recording.get("title") or ""), "pos": int(t.get("position") or 0),
                           "disc": int(medium.get("position") or 1), "of": int(medium.get("track-count") or len(medium.get("tracks") or [])),
                           "discs": len(media), "recording": recording.get("id"),
                           "artist": credit(t.get("artist-credit")) or credit(release.get("artist-credit")),
                           "ms": t.get("length") or recording.get("length") or 0})
    return tracks


def release_info(mbid: str):
    release = mb(f"release/{mbid}", inc="recordings artist-credits release-groups")
    if not release:
        return None
    group = release.get("release-group") or {}
    return {"id": mbid, "title": clean(release.get("title", "")), "artist": credit(release.get("artist-credit")),
            "year": year_of(group.get("first-release-date")) or year_of(release.get("date")),
            "tracks": release_tracks(release)}


def wanted(info: dict, track: dict) -> dict:
    """The values this release gives a song that matches `track`."""
    want = {"track": track["pos"], "tracks": track["of"], "year": info["year"], "albumartist": info["artist"],
            "album": info["title"], "title": track["title"], "artist": track["artist"]}
    if track["discs"] > 1:
        want.update({"disc": track["disc"], "discs": track["discs"]})
    return want


def change(song: dict, want: dict) -> dict:
    return {k: v for k, v in want.items() if v and song.get(k) != v}


def match_tracks(songs: list, tracks: list) -> dict:
    """song id -> (track, score): the best title match for each song, each track used once."""
    pairs = []
    for s in songs:
        for t in tracks:
            score = enrich.similar(s["title"], t["title"])
            if t["ms"] and s["seconds"] and abs(t["ms"] / 1000 - s["seconds"]) <= 4:
                score = min(1.0, score + 0.1)
            if score >= 0.62:
                pairs.append((score, s["id"], t["pos"], t["disc"], t))
    taken_songs, taken_tracks, found = set(), set(), {}
    for score, sid, pos, disc, t in sorted(pairs, key=lambda p: -p[0]):
        if sid in taken_songs or (pos, disc) in taken_tracks:
            continue
        taken_songs.add(sid)
        taken_tracks.add((pos, disc))
        found[sid] = (t, score)
    return found


def proposal(kind: str, key: str, info: dict, songs: list, found: dict, score: float, current: str) -> dict | None:
    if kind == "loose" and info["artist"].lower() == "various artists":
        score *= 0.8  # a compilation is rarely where the song belongs; ask for a look
    rows, left = [], []
    for s in songs:
        if s["id"] not in found:
            left.append({"id": s["id"], "title": s["title"]})
            continue
        track, fit = found[s["id"]]
        changes = change(s, wanted(info, track))
        if changes:
            rows.append({"id": s["id"], "title": s["title"], "score": round(fit, 3), "set": changes,
                         "before": {k: s.get(k) or "" for k in changes}})
    if not rows:
        return None
    return {"key": key, "kind": kind, "mbid": info["id"], "album": info["title"], "albumArtist": info["artist"],
            "year": info["year"], "current": current, "score": round(score, 3), "level": level(score),
            "songs": rows, "unmatched": left}


def propose_album(owner: str, name: str, songs: list) -> tuple:
    """(proposal or None, a few words on what happened)."""
    query = f'release:"{enrich.lucene(enrich.normalize(name))}"'
    if owner and owner.lower() != "various artists":
        query += f' AND artist:"{enrich.lucene(owner)}"'
    best = None
    for r in (mb("release/", query=query, limit=8) or {}).get("releases", []):
        fit = enrich.similar(name, r.get("title", ""))
        who = enrich.similar(owner, credit(r.get("artist-credit"))) if owner and owner.lower() != "various artists" else 0.8
        if fit < 0.6:
            continue
        count = r.get("track-count") or 0
        rank = (fit * 0.6 + who * 0.4, r.get("status") == "Official", count >= len(songs), -abs(count - len(songs)))
        if best is None or rank > best[0]:
            best = (rank, r)
    if best is None or best[0][0] < 0.65:
        return None, "no matching release"
    info = release_info(best[1]["id"])
    if not info:
        return None, "release could not be read"
    found = match_tracks(songs, info["tracks"])
    if not found:
        return None, "no song matched a track"
    covered = len(found) / len(songs)
    result = proposal("album", f"album:{owner} | {name}", info, songs, found, best[0][0] * (0.5 + 0.5 * covered), name)
    return result, f"{info['title']} - {len(found)} of {len(songs)} songs matched" if result else "nothing to improve"


def split_title(song: dict) -> tuple:
    title, artist = song["title"], song["artist"]
    if not artist:
        m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", title)
        if m:
            artist, title = m[1].strip(), m[2].strip()
    return title, artist


def pick_release(recording: dict, artist: str = ""):
    """Releases credited to the song's own artist first, then official albums, then the earliest."""
    def rank(r):
        group = r.get("release-group") or {}
        plain = not group.get("secondary-types")
        theirs = bool(artist) and enrich.similar(artist, credit(r.get("artist-credit"))) >= 0.7
        return (theirs, r.get("status") == "Official", group.get("primary-type") == "Album", plain, -(year_of(r.get("date")) or 9999))
    return max(recording.get("releases") or [None], key=lambda r: rank(r) if r else (-1,))


def find_recording(song: dict):
    title, artist = split_title(song)
    if not artist or not title:
        return None, 0.0
    query = f'recording:"{enrich.lucene(enrich.normalize(title))}" AND artist:"{enrich.lucene(artist)}"'
    best = None
    for r in (mb("recording/", query=query, limit=6) or {}).get("recordings", []):
        fit, who = enrich.similar(title, r.get("title", "")), enrich.similar(artist, credit(r.get("artist-credit")))
        if fit < 0.8 or who < 0.7 or not r.get("releases"):
            continue
        near = 0.1 if r.get("length") and song["seconds"] and abs(r["length"] / 1000 - song["seconds"]) <= 5 else 0
        score = min(1.0, fit * 0.55 + who * 0.35 + near + 0.0)
        if best is None or score > best[1]:
            best = (r, score)
    return best if best else (None, 0.0)


def proposals(songs: list, log=print, stop=lambda: False) -> list:
    """What MusicBrainz has for these songs, whether they are on the iPod or still in a folder. Nothing is kept here."""
    albums = defaultdict(list)
    loose = []
    for s in songs:
        if s["album"]:
            albums[(s["albumartist"] or s["artist"], s["album"])].append(s)
        else:
            loose.append(s)
    need = {k: v for k, v in albums.items() if any(not x["track"] or not x["year"] or not x["albumartist"] for x in v)}
    languages = {k: v for k, v in albums.items() if worth_a_language(v)}
    total = len(need) + len(loose) + len(languages)
    log(f"{len(need)} albums are missing numbers and {len(loose)} songs have no album. "
        f"{len(languages)} albums are asked of Apple for their language.")
    review, done = [], 0
    for (owner, name), group in sorted(need.items()):
        if stop():
            break
        done += 1
        try:
            result, note = propose_album(owner, name, group)
        except Exception as error:  # one album must not stop the scan
            result, note = None, f"failed: {error}"
        log(f"[{done}/{total}] {name} - {note}")
        if result:
            review.append(result)
    picked = defaultdict(list)  # release id -> [(song, recording, score)]
    for s in loose:
        if stop():
            break
        done += 1
        try:
            recording, score = find_recording(s)
        except Exception as error:
            recording, score = None, 0.0
            log(f"[{done}/{total}] {s['title']} - failed: {error}")
            continue
        release = pick_release(recording, split_title(s)[1]) if recording else None
        log(f"[{done}/{total}] {s['title']} - {'found on ' + release['title'] if release else 'not found'}")
        if release:
            picked[release["id"]].append((s, recording, score))
    for mbid, items in picked.items():
        info = release_info(mbid)
        if not info:
            continue
        found = {}
        for s, recording, score in items:
            track = next((t for t in info["tracks"] if t["recording"] == recording["id"]), None)
            if track is None:
                title, _ = split_title(s)
                track = max(info["tracks"], key=lambda t: enrich.similar(title, t["title"]), default=None)
            if track:
                found[s["id"]] = (track, score)
        mean = sum(score for _, score in found.values()) / len(found) if found else 0
        result = proposal("loose", f"loose:{mbid}", info, [s for s, _, _ in items], found, mean, "No album") if found else None
        if result:
            review.append(result)
    labels = Counter(s["genre"] for s in songs if s["genre"])
    for p in [p for p in review if p["kind"] == "loose"]:  # the album MusicBrainz put them on is the one to ask about
        if stop():
            break
        group = [s for s in loose if s["id"] in {r["id"] for r in p["songs"]}]
        try:
            add_language(p, group, apple_album(p["album"], p["albumArtist"], [p["year"]], len(group)), labels)
        except enrich.LOOKUP_FAILED:
            pass
    keyed = {p["key"]: p for p in review}
    for (owner, name), group in sorted(languages.items()):
        if stop():
            break
        done += 1
        try:
            found = apple_album(name, owner, [s["year"] for s in group], len(group))
        except enrich.LOOKUP_FAILED as error:
            log(f"[{done}/{total}] {name} - Apple failed ({type(error).__name__})")
            continue
        key = f"album:{owner} | {name}"
        p = keyed.get(key) or {"key": key, "kind": "album", "mbid": None, "album": name, "albumArtist": owner, "year": 0, "current": name,
                               "score": 0.0, "level": "low", "songs": [], "unmatched": [], "source": "itunes"}
        added = add_language(p, group, found, labels)
        language = language_of(found["genre"]) if found else None
        log(f"[{done}/{total}] {name} - " + (f"Apple: {language}" + ("" if added else ", as tagged") if language
                                             else f"Apple: {found['genre']}, no language" if found else "not in Apple's store"))
        if added and key not in keyed:
            p.update(score=found["score"], level=level(found["score"]))
            keyed[key] = p
            review.append(p)
    return review


# -- language, from Apple ---------------------------------------------------------------------------
# MusicBrainz rarely knows what language a song is sung in: a release's "language" is that of its track list, and
# few recordings are linked to a work that has one. Apple's store does: in India it files film music under its
# language, "Kannada", "Tamil", and "Bollywood" for Hindi. Where it names one, the album is offered that genre;
# "Regional Indian", "Soundtrack" and the rest name none, and nothing is offered.

ITUNES = "https://itunes.apple.com/search?"
LANGUAGES = {  # a language -> the genres that mean it
    "Hindi": ["Hindi", "Bollywood", "Болливуд"], "Kannada": ["Kannada"], "Tamil": ["Tamil"], "Telugu": ["Telugu"],
    "Malayalam": ["Malayalam"], "Marathi": ["Marathi"], "Punjabi": ["Punjabi"], "Bengali": ["Bengali", "Bangla"],
    "Gujarati": ["Gujarati"], "Bhojpuri": ["Bhojpuri"], "Odia": ["Odia", "Oriya"], "Assamese": ["Assamese"],
    "Urdu": ["Urdu"], "Rajasthani": ["Rajasthani"], "Haryanvi": ["Haryanvi"], "Konkani": ["Konkani"], "Tulu": ["Tulu"]}
_WORDS = {name.casefold(): language for language, names in LANGUAGES.items() for name in names}
# A genre that may well be hiding a language. An album tagged only "Pop" or "Rock" is not asked about.
MAYBE_A_LANGUAGE = re.compile(r"indian|regional|soundtrack|film|score|ethnic|world|unknown|misc", re.I)


def language_of(genre: str):
    """The language a genre names ("Punjabi Pop" is Punjabi), or None."""
    return next((_WORDS[w] for w in re.findall(r"\w+", (genre or "").casefold()) if w in _WORDS), None)


def worth_a_language(songs: list) -> bool:
    return any(not s.get("genre") or language_of(s["genre"]) or MAYBE_A_LANGUAGE.search(s["genre"]) for s in songs)


def genre_name(language: str, labels: Counter) -> str:
    """What the library already calls this language, its most used name for it ("Bollywood" or "Hindi"), else the language."""
    known = [(n, g) for g, n in labels.items() if language_of(g) == language]
    return max(known)[1] if known else language


def album_name(name: str) -> str:
    return re.sub(r"\s+-\s+(EP|Single)$", "", name or "")


def credit_fit(who: str, credits: str) -> float:
    """How well an artist matches the best of a list of credits ("Guru Kiran, Upendra & ..."), spaces and dots aside."""
    names = [n.strip() for n in re.split(r",|&|\band\b|\bfeat\.?|\bft\.?", credits or "") if n.strip()]
    squash = lambda text: re.sub(r"\W+", "", text.casefold())
    if any(squash(who) == squash(n) for n in names):
        return 1.0
    return max((similar(who, n) for n in names), default=0.0)


def apple_album(album: str, artist: str, years=(), songs: int = 0):
    """The album in Apple's Indian store, with its genre: {"genre", "album", "artist", "score"}, or None.

    Asked with the artist first, then without, as names are often written differently there. An album by someone else
    of the same name is taken only when every one of that name is filed under the same language, and then as a weaker
    match. Two answers that fit as well and name different languages (a film and its dub) are no answer, and a version
    whose name gives another language ("[Tamil Version]") counts for less. `songs`: how many the album has here, so a
    single of the same name is not taken for an album of several songs. An album whose own name gives a language is
    only matched to a version in that language."""
    who = first_credit(artist) if artist and artist.lower() != "various artists" else ""
    words, years = search_words(album), {y for y in years if y}
    if not words:
        return None
    own = language_of(album)
    theirs, others = [], []
    for term in ([f"{search_words(who)} {words}"] if who else []) + [words]:
        url = ITUNES + urllib.parse.urlencode({"term": term, "entity": "album", "country": "IN", "limit": 10})
        for r in (enrich.fetch(url, pace=enrich.ITUNES_DELAY) or {}).get("results", []):
            name = r.get("collectionName", "")
            fit = similar(album, album_name(name))
            if fit < 0.8 or not r.get("primaryGenreName") or (r.get("trackCount") or 0) < min(songs, 3):
                continue
            if own and language_of(r["primaryGenreName"]) not in (own, None):
                continue  # the album's own name says which version it is: "KGF Chapter 1 (Kannada)"
            owner = credit_fit(who, r.get("artistName", "")) if who else 0.8
            year = year_of(r.get("releaseDate"))
            near = 0.1 if years and year and min(abs(year - y) for y in years) <= 1 else 0.0
            dub = 0.15 if language_of(name) and language_of(name) != own else 0.0
            score = fit * 0.6 + owner * 0.4 + near - dub  # not capped yet: the year must still tell two perfect names apart
            (theirs if owner >= 0.5 else others).append((score, r))
        if theirs:
            break
    if theirs:
        theirs.sort(key=lambda x: -x[0])
        score, best = theirs[0]
        if len({language_of(r["primaryGenreName"]) for s, r in theirs if s >= score - 0.05} - {None}) > 1:
            return None
    else:
        same = [(s, r) for s, r in others if similar(album, album_name(r.get("collectionName", ""))) >= 0.9]
        languages = {language_of(r["primaryGenreName"]) for _, r in same}
        if len(languages) != 1 or None in languages:
            return None
        score, best = 0.7, max(same, key=lambda x: x[0])[1]
    return {"genre": best["primaryGenreName"], "album": best.get("collectionName", ""), "artist": best.get("artistName", ""), "score": round(min(1.0, score), 3)}


def add_language(p: dict, songs: list, found, labels: Counter) -> bool:
    """Gives the proposal the genre Apple's language means, for the songs not already tagged with it. Ticked at first only
    when it replaces no other language. False when there is nothing to change."""
    language = language_of(found["genre"]) if found else None
    if not language:
        return False
    genre = genre_name(language, labels)
    change = [s for s in songs if language_of(s["genre"]) != language]
    if not change:
        return False
    rows = {r["id"]: r for r in p["songs"]}
    for s in change:
        row = rows.get(s["id"])
        if row is None:
            row = rows[s["id"]] = {"id": s["id"], "title": s["title"], "score": found["score"], "set": {}, "before": {}}
            p["songs"].append(row)
        row["set"]["genre"], row["before"]["genre"] = genre, s["genre"]
    p["apple"] = {"genre": genre, "said": found["genre"], "album": found["album"], "artist": found["artist"], "score": found["score"]}
    if not any(language_of(s["genre"]) for s in change):
        p["default"] = DEFAULT[p["kind"]] + ["genre"]
    return True


def scan(songs: list, log=print, stop=lambda: False) -> list:
    review = proposals(songs, log, stop)
    if stop():  # what the last scan proposed for the rest stays
        found = {p["key"] for p in review}
        review += [p for p in load() if p["key"] not in found]
    review.sort(key=lambda p: (-p["score"], p["album"].lower()))
    enrich.HOME.mkdir(parents=True, exist_ok=True)
    REVIEW.write_text(json.dumps(review, indent=1))
    log("Stopped. Nothing was changed." if stop() else f"Done. {len(review)} proposals, {sum(len(p['songs']) for p in review)} songs. Nothing was changed.")
    return review


def load() -> list:
    return json.loads(REVIEW.read_text()) if REVIEW.exists() else []


def load_decisions() -> dict:
    return json.loads(DECISIONS.read_text()) if DECISIONS.exists() else {}


def decide(key: str, status: str, fields=None) -> dict:
    decisions = load_decisions()
    if status == "reset":
        decisions.pop(key, None)
    else:
        decisions[key] = {"status": status, **({"fields": fields} if fields is not None else {})}
    enrich.HOME.mkdir(parents=True, exist_ok=True)
    DECISIONS.write_text(json.dumps(decisions, indent=1))
    return decisions


def accept_all(accepted: dict) -> dict:
    """`accepted`: proposal key -> the field groups ticked on it."""
    decisions = load_decisions()
    decisions.update({key: {"status": "accepted", "fields": fields} for key, fields in accepted.items()})
    enrich.HOME.mkdir(parents=True, exist_ok=True)
    DECISIONS.write_text(json.dumps(decisions, indent=1))
    return decisions


def manifest(review: list, decisions: dict) -> dict:
    """The accepted proposals, with only the field groups that are ticked, as an `ipodctl retag` manifest."""
    songs = {}  # id -> values; what an earlier proposal gives a song stays
    def give(song_id, values):
        for k, v in values.items():
            songs.setdefault(song_id, {}).setdefault(k, v)
    for p in review:
        d = decisions.get(p["key"])
        if not d or d.get("status") != "accepted":
            continue
        allowed = {f for g in d.get("fields", p.get("default", DEFAULT[p["kind"]])) if g in GROUPS for f in GROUPS[g]}
        for s in p["songs"]:
            give(s["id"], {k: v for k, v in s["set"].items() if k in allowed})
        # A song of the album that was not matched goes with the rest: on its old name it would be a second album.
        together = {k: v for k, v in (("album", p["album"]), ("albumartist", p["albumArtist"])) if k in allowed and v}
        for u in p["unmatched"] if p["kind"] == "album" and together else []:
            give(u["id"], together)
    return {"version": 1, "songs": [{"id": i, "set": v} for i, v in songs.items() if v]}


def consume() -> None:
    """After a write: the accepted proposals are done, so they leave the review and the decisions."""
    review, decisions = load(), load_decisions()
    done = {k for k, d in decisions.items() if d.get("status") == "accepted"}
    REVIEW.write_text(json.dumps([p for p in review if p["key"] not in done], indent=1))
    DECISIONS.write_text(json.dumps({k: d for k, d in decisions.items() if k not in done}, indent=1))


def search_words(text: str) -> str:
    """Words to search for: no bracketed extras or "ft. ..." tails, and every alphabet kept, so an accent or a Kannada title survives."""
    text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", text)
    text = re.sub(r"\s(ft|feat)\b.*$", " ", text, flags=re.I)
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def attempts(field: str, text: str, artist: str) -> list:
    """Searches from strict to loose, the exact words first: what is found first is the closest. A list of credits is asked as its first name, and a name as
    plain words ("J.S. Bach" is "J. S. Bach" there), then the title alone, then each word, then each word roughly."""
    words = search_words(text)
    if not words:
        return []
    tokens = [enrich.lucene(w) for w in words.split()]
    who = search_words(first_credit(artist)) if artist.lower() != "various artists" else ""
    phrase = f'{field}:"{enrich.lucene(words)}"'
    exact = f'{field}:"{enrich.lucene(text.strip())}"'
    found = [f'{exact} AND artist:"{enrich.lucene(who)}"'] if who and exact != phrase else []
    if who:
        found += [f'{phrase} AND artist:"{enrich.lucene(who)}"',
                  f"{phrase} AND artist:({' AND '.join(enrich.lucene(w) for w in who.split())})"]
    found += [phrase, " AND ".join(f"{field}:{t}" for t in tokens)]
    if len(words) >= 3:
        found.append(" AND ".join(f"{field}:{t}~" for t in tokens))
    return found


def best_first(items: list, name, wanted: str, who, artist: str) -> list:
    """The closest name and artist first. Scores are Latin-only, so anything else keeps the order MusicBrainz gave."""
    return sorted(items, key=lambda r: -(enrich.similar(wanted, name(r)) * 0.7 + enrich.similar(first_credit(artist), who(r)) * 0.3))


def lookup(mode: str, title: str = "", artist: str = "", album: str = "") -> list:
    """Candidates for the edit form, as the values it can fill in: song -> title/artist/album/albumartist/year,
    album -> album/albumartist/year, artist -> artist. Read-only; answers are cached like every other lookup."""
    found, seen = [], set()
    def add(item):
        key = tuple(item.values())
        if key not in seen:
            seen.add(key)
            found.append(item)
    if mode == "song":
        if not artist:
            title, artist = split_title({"title": title, "artist": ""})
        recordings = []
        for query in attempts("recording", title, artist):
            recordings = (mb("recording/", query=query, limit=10) or {}).get("recordings", [])
            if recordings:
                break
        for r in best_first(recordings, lambda r: r.get("title", ""), title, lambda r: credit(r.get("artist-credit")), artist)[:8]:
            release = pick_release(r, artist) or {}
            add({"title": clean(r.get("title", "")), "artist": credit(r.get("artist-credit")), "album": clean(release.get("title", "")),
                 "albumartist": credit(release.get("artist-credit")), "year": year_of(release.get("date"))})
    elif mode == "album":
        releases = []
        for query in attempts("release", album, artist):
            releases = (mb("release/", query=query, limit=10) or {}).get("releases", [])
            if releases:
                break
        for r in best_first(releases, lambda r: r.get("title", ""), album, lambda r: credit(r.get("artist-credit")), artist)[:8]:
            add({"album": clean(r.get("title", "")), "albumartist": credit(r.get("artist-credit")), "year": year_of(r.get("date"))})
    elif mode == "artist":
        if not artist:
            return []
        # Plain words, not a phrase: "J.S. Bach" is "J. S. Bach" there, and a phrase would miss it.
        for r in (mb("artist/", query=search_words(artist) or artist, limit=8) or {}).get("artists", []):
            add({"artist": clean(r.get("name", "")), "note": r.get("disambiguation") or r.get("type") or ""})
    return found


# -- songs being added ----------------------------------------------------------------------------
# A song still in its folder is looked up with everything its file knows, not only its name: the album, the
# artist, its length, its place on the disc, how many tracks the disc has, the year, and an ISRC or the
# MusicBrainz ids when the file carries them. Only the title (or an id) is required; every other field only
# raises a recording or release that agrees, so a typo in one of them never hides the right answer. Each song
# gets several candidates, best first, and the page lets you take one, change it, or keep the file's tags.

SONG_FIELDS = ("title", "artist", "album", "albumartist", "year", "track", "tracks", "disc", "discs")
GENERIC_TITLE = re.compile(r"^(track|audio track|piste|titel|untitled|unknown)?\s*\d*$", re.I)  # what a ripper names a song it knows nothing of


def similar(a: str, b: str) -> float:
    """`enrich.similar`, and for names it cannot compare (it keeps only a-z and digits) the words themselves, so a
    Kannada or Japanese title is scored instead of counting as nothing."""
    if enrich.normalize(a) and enrich.normalize(b):
        return enrich.similar(a, b)
    a, b = search_words(a).casefold(), search_words(b).casefold()
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def hints(song: dict, with_album: bool = True) -> str:
    """The optional clauses: each one that matches raises a recording, none of them is needed."""
    found = []
    who = first_credit(song.get("artist") or song.get("albumartist") or "")
    if who and who.lower() != "various artists":
        found.append(f'artist:"{enrich.lucene(search_words(who) or who)}"^3')
    if with_album and song.get("album"):
        found.append(f'release:"{enrich.lucene(search_words(song["album"]) or song["album"])}"^2')
    if song.get("seconds"):
        ms = int(song["seconds"] * 1000)
        found.append(f"dur:[{max(0, ms - 4000)} TO {ms + 4000}]^2")
    if song.get("track"):
        found.append(f"tnum:{int(song['track'])}")
    if song.get("tracks"):
        found.append(f"tracks:{int(song['tracks'])}")
    if song.get("year"):
        found.append(f"date:{int(song['year'])}*")
    found += ["status:official", "primarytype:album", "video:false"]
    return " ".join(found)


def recording_queries(song: dict) -> list:
    """From strict to loose: the ids first, then the title as a phrase, as words, roughly, and, for a song whose name
    says nothing ("Track 03"), its album, artist and place on the disc instead."""
    found = []
    if song.get("mbRecording"):
        found.append(f"rid:{enrich.lucene(song['mbRecording'])}")
    if song.get("isrc"):
        found.append(f"isrc:{enrich.lucene(song['isrc'].replace('-', '').upper())}")
    title = split_title({"title": song.get("title") or "", "artist": song.get("artist") or ""})[0]
    words = search_words(title)
    if words and not GENERIC_TITLE.match(words):
        tokens = [enrich.lucene(w) for w in words.split()]
        extra = hints(song)
        found.append(f'+recording:"{enrich.lucene(words)}" {extra}')
        if len(tokens) > 1:
            found.append(f"+({' AND '.join(f'recording:{t}' for t in tokens)}) {extra}")
        found.append(f"+({' AND '.join(f'recording:{t}~' for t in tokens)}) {extra}")
    who = first_credit(song.get("artist") or song.get("albumartist") or "")
    if song.get("album") and who:
        required = f'+release:"{enrich.lucene(search_words(song["album"]) or song["album"])}" +artist:"{enrich.lucene(search_words(who) or who)}"'
        found.append(f"{required} {hints({**song, 'artist': '', 'albumartist': '', 'track': 0}, with_album=False)}" + (f" tnum:{int(song['track'])}^4" if song.get("track") else ""))
    return found


def candidate_score(song: dict, c: dict) -> float:
    """How well a candidate fits what the file says. Only what the file knows is weighed, so a file without a year or
    a length is not punished for it, and a title that says nothing is not counted against the right recording."""
    parts = []
    title = split_title({"title": song.get("title") or "", "artist": song.get("artist") or ""})[0]
    named = bool(title) and not GENERIC_TITLE.match(search_words(title))
    if named:
        parts.append((0.35, similar(title, c["title"])))
    who = first_credit(song.get("artist") or song.get("albumartist") or "")
    if who:
        parts.append((0.25, max(similar(who, c["artist"]), similar(who, c["albumartist"]))))
    if song.get("album"):
        parts.append((0.15, similar(song["album"], c["album"])))
    if song.get("seconds") and c.get("seconds"):
        gap = abs(song["seconds"] - c["seconds"])
        parts.append((0.15, 1.0 if gap <= 3 else max(0.0, 1 - (gap - 3) / 12)))
    if song.get("track") and c.get("track"):
        parts.append((0.04 if named else 0.3, 1.0 if song["track"] == c["track"] else 0.0))  # without a name, its place on the album is what says which song it is
    if song.get("tracks") and c.get("tracks"):
        parts.append((0.03, 1.0 if song["tracks"] == c["tracks"] else 0.0))
    if song.get("year") and c.get("year"):
        parts.append((0.03, 1.0 if song["year"] == c["year"] else 0.5 if abs(song["year"] - c["year"]) <= 1 else 0.0))
    if not parts:
        return 0.0
    score = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
    if song.get("mbRecording") and c.get("recording") == song["mbRecording"] or song.get("mbRelease") and c.get("release") == song["mbRelease"]:
        score = max(score, 0.95)  # the file was tagged from this very entry
    bonus = (0.02 if c.get("official") else 0) + (0.05 if c.get("whole") else 0)  # one release for the whole folder keeps an album together
    return round(min(1.0, score + bonus), 3)


def cover_links(release: str, group: str = "") -> dict:
    """The Cover Art Archive's front image of a release, or of its release group when the release has none of its own."""
    if not release:
        return {}
    links = {"cover": f"https://coverartarchive.org/release/{release}/front-250", "coverLarge": f"https://coverartarchive.org/release/{release}/front-500"}
    if group:
        links["coverGroup"] = f"https://coverartarchive.org/release-group/{group}/front-500"
    return links


def from_recording(r: dict) -> list:
    """One candidate for each release a recording is on, with its place on that release."""
    found = []
    for rel in r.get("releases") or []:
        group = rel.get("release-group") or {}
        media = (rel.get("media") or [{}])[0]
        track = (media.get("track") or [{}])[0]
        number = track.get("number") or ""
        position = int(number) if str(number).isdigit() else 0
        offset = media.get("track-offset")
        if not position and isinstance(offset, int):
            position = offset + 1
        discs = rel.get("count") if isinstance(rel.get("count"), int) else 0
        kinds = [group.get("primary-type") or ""] + (group.get("secondary-types") or [])
        found.append({"recording": r.get("id", ""), "release": rel.get("id", ""), "title": clean(track.get("title") or r.get("title", "")),
                      "artist": credit(r.get("artist-credit")), "album": clean(rel.get("title", "")),
                      "albumartist": credit(rel.get("artist-credit")) or credit(r.get("artist-credit")),
                      "year": year_of(rel.get("date")), "track": position, "tracks": int(media.get("track-count") or 0),
                      "disc": int(media.get("position") or 0) if discs > 1 else 0, "discs": discs if discs > 1 else 0,
                      "seconds": round((track.get("length") or r.get("length") or 0) / 1000), "official": rel.get("status") == "Official",
                      "note": " · ".join(x for x in [" ".join(k for k in kinds if k), rel.get("country") or "", (media.get("format") or "")] if x),
                      **cover_links(rel.get("id", ""), group.get("id", ""))})
    return found


def from_release(info: dict, track: dict, release: dict | None = None) -> dict:
    """A candidate for a song matched to a track of a release that was read whole."""
    group = (release or {}).get("release-group") or {}
    return {"recording": track.get("recording") or "", "release": info["id"], "title": track["title"], "artist": track["artist"],
            "album": info["title"], "albumartist": info["artist"], "year": info["year"], "track": track["pos"], "tracks": track["of"],
            "disc": track["disc"] if track["discs"] > 1 else 0, "discs": track["discs"] if track["discs"] > 1 else 0,
            "seconds": round((track.get("ms") or 0) / 1000), "official": (release or {}).get("status", "Official") == "Official",
            "note": "the whole album matched", "whole": True, **cover_links(info["id"], group.get("id", ""))}


def rank(song: dict, candidates: list, limit: int = 8) -> list:
    """Scored, best first, one of each: two releases that give a song the same values are one choice."""
    seen, found = set(), []
    for c in sorted(({**c, "score": candidate_score(song, c)} for c in candidates), key=lambda c: -c["score"]):
        key = tuple(c.get(k) for k in SONG_FIELDS)
        if key in seen or c["score"] < 0.35:
            continue
        seen.add(key)
        found.append({**c, "level": level(c["score"]), "id": hashlib.sha1(repr(key).encode()).hexdigest()[:12]})
        if len(found) >= limit:
            break
    return found


def search_song(song: dict, enough: int = 12) -> list:
    """Candidates for one song, from as many of the queries as it takes to have a few to choose from."""
    found, asked = [], 0
    for query in recording_queries(song):
        recordings = (mb("recording/", query=query, limit=15) or {}).get("recordings", [])
        asked += 1
        for r in recordings:
            found += from_recording(r)
        if len({c["recording"] for c in found}) >= enough or asked >= 3 or (found and query.startswith(("rid:", "isrc:"))):
            break
    return rank(song, found)


def search_album(songs: list) -> dict:
    """path -> a candidate from the one release the whole folder fits best, so an album gets one set of numbers."""
    first = songs[0]
    album, who = first.get("album") or "", first_credit(first.get("albumartist") or first.get("artist") or "")
    info, release = None, None
    if first.get("mbRelease") and all(s.get("mbRelease") == first["mbRelease"] for s in songs):
        info = release_info(first["mbRelease"])
    if info is None and album:
        query = f'+release:"{enrich.lucene(search_words(album) or album)}"'
        if who and who.lower() != "various artists":
            query += f' artist:"{enrich.lucene(search_words(who) or who)}"^3'
        count = max([len(songs)] + [s.get("tracks") or 0 for s in songs])
        years = {s["year"] for s in songs if s.get("year")}
        query += f" tracks:{count}^2" + (f" date:{min(years)}*" if years else "") + " status:official primarytype:album"
        best = None
        for r in (mb("release/", query=query, limit=10) or {}).get("releases", []):
            fit = similar(album, r.get("title", ""))
            if fit < 0.6:
                continue
            owner = similar(who, credit(r.get("artist-credit"))) if who and who.lower() != "various artists" else 0.8
            tracks = r.get("track-count") or 0
            key = (fit * 0.6 + owner * 0.4, r.get("status") == "Official", tracks >= len(songs), -abs(tracks - count))
            if best is None or key > best[0]:
                best = (key, r)
        if best and best[0][0] >= 0.65:
            release = best[1]
            info = release_info(release["id"])
    if not info:
        return {}
    found = match_tracks([{**s, "id": s["path"]} for s in songs], info["tracks"])
    return {path: from_release(info, track, release) for path, (track, _) in found.items()}


def look_up_songs(songs: list, log=print, stop=lambda: False, genres=()) -> dict:
    """path -> candidates, for songs still in their folder. Albums are asked as albums first, then every song on its
    own, so each has other choices too. Then the album each song most likely belongs to is asked of Apple for its
    language, which its candidates on that album carry as a genre. `genres`: those the library uses, so a language
    keeps the name it already has there. Nothing is kept here and nothing is written."""
    albums = defaultdict(list)
    for s in songs:
        if s.get("album"):
            albums[(s.get("albumartist") or s.get("artist") or "", s["album"])].append(s)
    whole = {}
    for (owner, name), group in albums.items():
        if stop() or len(group) < 2:
            continue
        try:
            whole.update(search_album(group))
            log(f"Album {name}: {sum(1 for s in group if s['path'] in whole)} of {len(group)} songs found on one release")
        except enrich.LOOKUP_FAILED as error:
            log(f"Album {name}: failed ({type(error).__name__})")
    matches = {}
    for n, s in enumerate(songs, 1):
        if stop():
            break
        try:
            found = search_song(s)
        except enrich.LOOKUP_FAILED as error:
            log(f"[{n}/{len(songs)}] {s['title']} - failed ({type(error).__name__})")
            found = []
        if s["path"] in whole:
            found = rank(s, [whole[s["path"]]] + found)
        matches[s["path"]] = found
        best = found[0] if found else None
        log(f"[{n}/{len(songs)}] {s['title']} - " + (f"{len(found)} found, best: {best['title']} on {best['album']}" if best else "not found"))
    give_languages(songs, matches, Counter(g for g in [*genres, *(s.get("genre") for s in songs)] if g), log, stop)
    return matches


def give_languages(songs: list, matches: dict, labels: Counter, log, stop) -> None:
    """Apple's language for the album of each song's best candidate, as the genre of every candidate on that album."""
    albums = defaultdict(list)  # (album artist, album) -> songs whose best candidate is on it
    for s in songs:
        best = (matches.get(s["path"]) or [None])[0]
        if best and best.get("album") and worth_a_language([s]):
            albums[(best["albumartist"], best["album"])].append(s)
    languages = {}
    for (owner, name), group in albums.items():
        if stop():
            return
        try:
            found = apple_album(name, owner, [c["year"] for s in group for c in matches[s["path"]][:1]], len(group))
        except enrich.LOOKUP_FAILED as error:
            log(f"Album {name}: Apple failed ({type(error).__name__})")
            continue
        language = language_of(found["genre"]) if found else None
        log(f"Album {name}: " + (f"Apple files it under {found['genre']}" + ("" if language else ", no language") if found else "not in Apple's store"))
        if language:
            languages[(fold(owner), fold(name))] = language
    for s in songs:
        for c in matches.get(s["path"]) or []:
            language = languages.get((fold(c["albumartist"]), fold(c["album"])))
            if language and language_of(s.get("genre") or "") != language:
                c["genre"] = genre_name(language, labels)


def fold(text: str) -> str:
    return (text or "").casefold().strip()


# -- artists ------------------------------------------------------------------------------------

def first_credit(name: str) -> str:
    return re.split(r",|&|\bfeat\.?|\bft\.?", name)[0].strip()


def find_artist(who: str, albums: list):
    """A MusicBrainz artist id. An album of theirs tells two people of one name apart, so it is asked first.
    Plain words, not a phrase: "J.S. Bach" is "J. S. Bach" there."""
    for album in albums[:2]:
        query = f'release:"{enrich.lucene(enrich.normalize(album) or album)}" AND artist:"{enrich.lucene(who)}"'
        for r in (mb("release/", query=query, limit=5) or {}).get("releases", []):
            for c in r.get("artist-credit") or []:
                artist = c.get("artist") or {}
                if enrich.similar(who, artist.get("name", "")) >= 0.8:
                    return artist["id"]
    for r in (mb("artist/", query=enrich.normalize(who) or who, limit=5) or {}).get("artists", []):
        if enrich.similar(who, r.get("name", "")) >= 0.85:
            return r["id"]
    return None


def wikimedia_picture(artist: dict, width: int = 600):
    """The address of the photo a MusicBrainz artist links to: its own image link, or the one on Wikidata."""
    relations = artist.get("relations") or []
    links = {r.get("type"): (r.get("url") or {}).get("resource", "") for r in relations}
    name = links.get("image", "").rsplit("File:", 1)[-1] if "File:" in links.get("image", "") else None
    if not name and links.get("wikidata"):
        entity = links["wikidata"].rsplit("/", 1)[-1]
        data = enrich.fetch(f"https://www.wikidata.org/wiki/Special:EntityData/{entity}.json") or {}
        claims = ((data.get("entities") or {}).get(entity) or {}).get("claims") or {}
        for claim in claims.get("P18") or []:
            name = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            if name:
                break
    return f"https://commons.wikimedia.org/wiki/Special:FilePath/{urllib.parse.quote(urllib.parse.unquote(name))}?width={width}" if name else None


def deezer_artists(name: str) -> list:
    """Artists of this name with a real picture (an empty one has no id in its address), best known first."""
    url = "https://api.deezer.com/search/artist?" + urllib.parse.urlencode({"q": name, "limit": 8})
    found = [a for a in (enrich.fetch(url) or {}).get("data", [])
             if a.get("picture_xl") and "/artist//" not in a["picture_xl"] and enrich.similar(name, a.get("name", "")) >= 0.85]
    return sorted(found, key=lambda a: -(a.get("nb_fan") or 0))


def load_artists() -> dict:
    return json.loads(ARTISTS.read_text()) if ARTISTS.exists() else {}


def save_artist(name: str, record: dict) -> None:
    artists = load_artists()
    artists[name] = record
    enrich.HOME.mkdir(parents=True, exist_ok=True)
    temporary = ARTISTS.with_suffix(".tmp")  # the page may be reading it
    temporary.write_text(json.dumps(artists, indent=1))
    temporary.replace(ARTISTS)


PICTURE_SIZE = 480  # the largest it is ever shown; a photo at full size only costs time to decode


def shrink_picture(file) -> None:
    sizes = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(file)], capture_output=True, text=True).stdout
    if max([int(n) for n in re.findall(r"pixel\w+: (\d+)", sizes)] or [0]) > PICTURE_SIZE:
        subprocess.run(["sips", "-Z", str(PICTURE_SIZE), str(file)], capture_output=True)


def keep_picture(source) -> str:
    """Kept under its content, not its name: two artists' `cover.jpg` are two pictures, and a name needs no escaping."""
    PICTURES.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(source.read_bytes()).hexdigest()
    if source.suffix.lower() in enrich.NEEDS_PNG:
        name += ".png"
        enrich.to_png(source, PICTURES / name)
    else:
        name += source.suffix.lower()
        shutil.copyfile(source, PICTURES / name)
    shrink_picture(PICTURES / name)
    return name


def shrink_pictures() -> None:
    """Pictures kept before they were sized. Once is enough: a new one is sized as it arrives."""
    done = PICTURES / ".sized"
    if PICTURES.exists() and not done.exists():
        for file in PICTURES.glob("*.*"):
            shrink_picture(file)
        done.touch()


def picture_from(url: str):
    source = enrich.download_image(url)
    return keep_picture(source) if source else None


def look_up_artist(name: str, albums: list) -> dict:
    """One artist's facts from MusicBrainz and a picture: the one MusicBrainz links to, so it is surely them,
    else Deezer. A picture chosen by hand stays. Several credited names are looked up as the first of them."""
    old = load_artists().get(name) or {}
    record = {"looked": True, "picture": old.get("picture"), "pinned": old.get("pinned", False)}
    if name.lower() == "various artists":
        return record
    who = first_credit(name)
    artist_id = find_artist(who, albums)
    artist = mb(f"artist/{artist_id}", inc="url-rels tags") if artist_id else None
    if artist:
        span = artist.get("life-span") or {}
        tags = sorted(artist.get("tags") or [], key=lambda t: -(t.get("count") or 0))
        record.update({"mbid": artist_id, "credit": clean(artist.get("name", "")) if who != name else None, "type": artist.get("type"),
                       "country": artist.get("country") or (artist.get("area") or {}).get("name"),
                       "begin": year_of(span.get("begin")), "end": year_of(span.get("end")), "about": artist.get("disambiguation") or "",
                       "tags": [t["name"] for t in tags[:4]]})
    if not record["pinned"]:
        candidates = [wikimedia_picture(artist)] if artist else []
        candidates += [a["picture_xl"] for a in deezer_artists(who)[:1]]
        for url in filter(None, candidates):
            try:
                picture = picture_from(url)
            except OSError:
                continue
            if picture:
                record["picture"] = picture
                break
    return record


def scan_artists(wanted: dict, log, stop) -> bool:
    """`wanted`: artist -> their album names. Saved one by one, so a stopped scan keeps what it found."""
    total = len(wanted)
    log(f"Looking up {total} artists on MusicBrainz. Nothing changes on the iPod.")
    log(f"[0/{total}] starting")
    found = 0
    for number, (name, albums) in enumerate(sorted(wanted.items()), 1):
        if stop():
            log(f"Stopped after {number - 1}. What was found is kept; press the button again to carry on.")
            return False
        try:
            record = look_up_artist(name, albums)
            save_artist(name, record)
            found += bool(record.get("picture"))
            log(f"[{number}/{total}] {name} - {'picture found' if record.get('picture') else 'no picture'}")
        except Exception as error:  # one artist must not stop the rest
            log(f"[{number}/{total}] {name} - failed: {error}")
    log(f"Done. Pictures for {found} of {total}.")
    return True


def search_artist_pictures(name: str) -> dict:
    """Pictures to choose from for the page, in the shape of `enrich.search_covers`."""
    results, failed = [], []
    try:
        artist_id = find_artist(first_credit(name), [])
        linked = wikimedia_picture(mb(f"artist/{artist_id}", inc="url-rels")) if artist_id else None
        if linked:
            results.append({"source": "musicbrainz", "title": name, "artist": "", "image": linked, "thumb": linked.replace("width=600", "width=200")})
    except (OSError, ValueError):
        failed.append("MusicBrainz")
    try:
        results += [{"source": "deezer", "title": a.get("name", ""), "artist": "", "image": a["picture_xl"], "thumb": a.get("picture_medium") or a["picture_xl"]}
                    for a in deezer_artists(first_credit(name))]
    except (OSError, ValueError):
        failed.append("Deezer")
    return {"results": results, "failed": failed}
