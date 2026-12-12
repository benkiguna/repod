"""Accepting proposals, one or all at once."""
import json
import unittest
from collections import Counter
from unittest import mock

from harness import Case, enrich

import meta


class Accepting(Case):
    def proposals(self):
        proposal = {"kind": "album", "album": "A", "albumArtist": "B", "year": 1999, "current": "A", "score": .9, "level": "high", "unmatched": []}
        song = self.state()["library"]["songs"][0]
        enrich.HOME.mkdir(parents=True, exist_ok=True)
        rows = [{"id": song["id"], "title": "x", "score": 1, "set": {"year": 1999}, "before": {"year": 0}}]
        meta.REVIEW.write_text(json.dumps([{**proposal, "key": "album:one", "songs": rows}, {**proposal, "key": "album:two", "songs": []}]))

    def test_many_at_once(self):
        self.proposals()
        status, answer = self.post("/api/meta-accept", {"accept": {"album:one": ["year"], "album:two": ["tracks"]}})
        self.assertEqual(status, 200)
        self.assertEqual(answer["decisions"]["album:one"], {"status": "accepted", "fields": ["year"]})
        self.assertEqual(self.get("/api/meta")["decisions"]["album:two"]["status"], "accepted")

    def test_unknown_proposals_and_fields_are_refused(self):
        self.proposals()
        self.assertEqual(self.post("/api/meta-accept", {"accept": {"album:nope": ["year"]}})[0], 400)
        self.assertEqual(self.post("/api/meta-accept", {"accept": {"album:one": ["nonsense"]}})[0], 400)
        self.assertEqual(self.post("/api/meta-accept", {"accept": "everything"})[0], 400)


class Languages(unittest.TestCase):
    """Apple's genre as a language, offered as the genre of an album."""

    def answer(self, *albums):
        results = [{"collectionName": a, "artistName": who, "primaryGenreName": genre, "releaseDate": f"{year}-05-01T07:00:00Z"} for a, who, genre, year in albums]
        return mock.patch.object(enrich, "fetch", lambda url, **_: {"results": results})

    def test_genres_that_name_a_language(self):
        self.assertEqual([meta.language_of(g) for g in ("Bollywood", "Punjabi Pop", "Болливуд", "Kannada", "Regional Indian", "Soundtrack", "")],
                         ["Hindi", "Punjabi", "Hindi", "Kannada", None, None, None])

    def test_the_name_the_library_already_uses(self):
        labels = Counter({"Bollywood": 33, "Hindi": 2, "Kannada": 133})
        self.assertEqual(meta.genre_name("Hindi", labels), "Bollywood")
        self.assertEqual(meta.genre_name("Tamil", labels), "Tamil")

    def test_only_albums_that_may_hide_a_language_are_asked(self):
        self.assertTrue(meta.worth_a_language([{"genre": "Pop"}, {"genre": ""}]))
        self.assertTrue(meta.worth_a_language([{"genre": "Indian Soundtracks"}]))
        self.assertFalse(meta.worth_a_language([{"genre": "R&B"}, {"genre": "Pop"}]))

    def test_the_album_and_its_artist(self):
        with self.answer(("Kirik Party (Original Motion Picture Soundtrack)", "B. Ajaneesh Loknath", "Kannada", 2016),
                         ("Kirik Party", "Someone Else", "Telugu", 2016)):
            found = meta.apple_album("Kirik Party", "B. Ajaneesh Loknath", [2016])
        self.assertEqual(found["genre"], "Kannada")

    def test_a_film_and_its_dub_are_no_answer(self):
        with self.answer(("Vikram", "Anirudh Ravichander", "Tamil", 2022), ("Vikram", "Anirudh Ravichander", "Telugu", 2022)):
            self.assertIsNone(meta.apple_album("Vikram", "Anirudh Ravichander", [2022]))

    def test_the_year_tells_two_films_apart(self):
        with self.answer(("Vikram", "Anirudh Ravichander", "Tamil", 2022), ("Vikram", "Anirudh Ravichander", "Telugu", 1986)):
            self.assertEqual(meta.apple_album("Vikram", "Anirudh Ravichander", [2022])["genre"], "Tamil")

    def test_another_album_is_not_taken(self):
        with self.answer(("Power Star Hits", "Someone", "Kannada", 2010)):
            self.assertIsNone(meta.apple_album("Power", "S. Thaman", []))

    def proposal(self):
        return {"key": "album:A | B", "kind": "album", "album": "B", "albumArtist": "A", "songs": [], "unmatched": []}

    def test_an_empty_genre_is_ticked_and_another_language_is_not(self):
        found = {"genre": "Bollywood", "album": "B", "artist": "A", "score": 0.95}
        p = self.proposal()
        self.assertTrue(meta.add_language(p, [{"id": 1, "title": "x", "genre": ""}, {"id": 2, "title": "y", "genre": "Hindi"}], found, Counter({"Hindi": 3})))
        self.assertEqual([(r["id"], r["set"]) for r in p["songs"]], [(1, {"genre": "Hindi"})])
        self.assertIn("genre", p["default"])
        other = self.proposal()
        meta.add_language(other, [{"id": 3, "title": "z", "genre": "Kannada"}], found, Counter())
        self.assertNotIn("default", other)
        self.assertFalse(meta.add_language(self.proposal(), [{"id": 4, "title": "w", "genre": "Bollywood"}], found, Counter()))

    def test_the_genre_joins_what_musicbrainz_proposed(self):
        p = {**self.proposal(), "songs": [{"id": 1, "title": "x", "score": 1, "set": {"track": 1}, "before": {"track": 0}}], "unmatched": [{"id": 2, "title": "y"}],
             "album": "B (OST)"}
        meta.add_language(p, [{"id": 1, "title": "x", "genre": ""}, {"id": 2, "title": "y", "genre": ""}], {"genre": "Tamil", "album": "B", "artist": "A", "score": 0.9}, Counter())
        accepted = {p["key"]: {"status": "accepted", "fields": ["tracks", "album", "genre"]}}
        self.assertEqual(meta.manifest([p], accepted)["songs"], [{"id": 1, "set": {"track": 1, "genre": "Tamil"}}, {"id": 2, "set": {"genre": "Tamil", "album": "B (OST)"}}])
        self.assertEqual(meta.manifest([p], {p["key"]: {"status": "accepted"}})["songs"], [{"id": 1, "set": {"track": 1, "genre": "Tamil"}}, {"id": 2, "set": {"genre": "Tamil", "albumartist": "A"}}])

    def test_one_of_several_credits(self):
        with self.answer(("Bannada Gejje (Original Motion Picture Soundtrack)", "S.P. Balasubrahmanyam & Hamsalekha", "Kannada", 1990)):
            self.assertEqual(meta.apple_album("Bannada Gejje", "Hamsalekha")["score"], 1.0)
        self.assertEqual(meta.credit_fit("Gurukiran", "Guru Kiran, Upendra & Murali Mohan"), 1.0)

    def test_a_dub_counts_for_less(self):
        with self.answer(("Guru (Original Motion Picture Soundtrack)", "A.R. Rahman", "Bollywood", 2006),
                         ("Guru (Original Motion Picture Soundtrack) [Tamil Version]", "A.R. Rahman", "Tamil", 2006)):
            self.assertEqual(meta.apple_album("Guru", "A.R. Rahman", [2006])["genre"], "Bollywood")

    def test_someone_elses_album_only_when_the_name_says_one_language(self):
        with self.answer(("Badlapur (Original Motion Picture Soundtrack)", "Sachin-Jigar", "Bollywood", 2015)):
            self.assertEqual(meta.apple_album("Badlapur", "Arijit Singh"), {"genre": "Bollywood", "album": "Badlapur (Original Motion Picture Soundtrack)", "artist": "Sachin-Jigar", "score": 0.7})
        with self.answer(("Murder 2 (Original Motion Picture Soundtrack)", "Siddharth Haldipur", "Bollywood", 2011), ("Murder 2 - Single", "Pramod Premi", "Bhojpuri", 2020)):
            self.assertIsNone(meta.apple_album("Murder 2", "Somebody"))
