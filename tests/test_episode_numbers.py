"""Episode numbers from file names: the usual "[Group] Title - 05 (1080p)"
release naming, files with no number (numbered in file order, flagged for
Needs a look), and the numbers the user stores for them."""
import unittest

from tests import support
from animehub import database, library, streaming
from animehub.config import config, CONFIG, apply_config


class ParseTests(unittest.TestCase):
    def test_release_naming(self):
        for name, n in (("[SubsPlease] Frieren - 01 (1080p) [ABCD1234].mkv", 1),
                        ("86 - 01.mkv", 1), ("Mob Psycho 100 - 03.mkv", 3),
                        ("Frieren - 05v2.mkv", 5), ("Hunter x Hunter (2011) - 148.mkv", 148),
                        ("Re Zero - Starting Life - 05.mkv", 5), ("Show - 01-02.mkv", 1),
                        ("Show - 2nd Season - 03.mkv", 3), ("Frieren S01E05.mkv", 5),
                        ("Show - 1080p.mkv", None), ("Show 05.mkv", None),
                        # a recap between 12 and 13 is no episode 12
                        ("Show - 12.5.mkv", None), ("Show - 12.mkv", 12), ("Show - 12. Title.mkv", 12),
                        # an E-token inside a tag is no episode number
                        ("Show - 05 (BD 1080p DDP5.1 E2).mkv", 5), ("Show - 07 [E3].mkv", 7), ("Show E04 [1080p].mkv", 4),
                        # S6-1: version suffix after SxxEyy / Exx
                        ("Show S01E05v2.mkv", 5), ("[G] Show S02E03v2 [1080p].mkv", 3), ("Show E04v2.mkv", 4),
                        ("Show.S01E05v2.1080p.mkv", 5), ("Show.S01E05.1080p.mkv", 5), ("Show.E05.720p.mkv", 5),
                        # S6-2: decimal ".5" recaps stay unread in Episode N / E / SxxEyy / EP forms
                        ("Show Episode 12.5.mp4", None), ("Show Episode 12.5 (Dub).mp4", None),
                        ("Show E12.5.mkv", None), ("Show S01E12.5.mkv", None), ("Show EP12.5.mkv", None),
                        ("Show Episode 12.mp4", 12), ("Show Episode 12v2.mp4", 12),
                        # S6-7: whichever of Episode N and E-token comes first wins
                        ("Show Episode 12 - E3 Expo.mkv", 12), ("Show - E05 - Episode 6 recap.mkv", 5)):
            with self.subTest(name=name):
                self.assertEqual(library.parse_ep_number(name), n)

    def test_more_names_that_say_the_number(self):
        for name, n in (("Show Name EP05.mkv", 5), ("Show Ep.12 [1080p].mkv", 12), ("Show EP 3v2.mkv", 3),
                        ("Show Name - 1x05.mkv", 5), ("Show Name 第05話.mkv", 5),
                        ("[Group] Show_Name_-_05_[1080p].mkv", 5),
                        # no episode in these
                        ("Show 1920x1080.mkv", None), ("Deep 3.mkv", None), ("Show [EP05].mkv", None)):
            with self.subTest(name=name):
                self.assertEqual(library.parse_ep_number(name), n)


class FolderNumberTests(unittest.TestCase):
    """A bare number is read only when the folder's files agree on it."""
    def test_bare_numbers_across_a_folder(self):
        for names, want in (
                (["[G] Show Name 05 [1080p].mkv", "[G] Show Name 06 [1080p].mkv"], [5, 6]),
                (["Show.Name.05.1080p.WEB.x264.mkv", "Show.Name.06.1080p.WEB.x264.mkv"], [5, 6]),
                (["Show.Name.2019.05.1080p.mkv", "Show.Name.2019.06.1080p.mkv"], [5, 6]),
                (["05.mkv", "06.mkv"], [5, 6]),
                (["05 - The 3 Kings.mkv", "06 - Two Roads.mkv"], [5, 6]),
                (["Mob Psycho 100 05.mkv", "Mob Psycho 100 06.mkv"], [5, 6]),
                (["Show 05 DDP5.1.mkv", "Show 06 DDP5.1.mkv"], [5, 6])):
            with self.subTest(names=names):
                got = library.folder_numbers(names)
                self.assertEqual([got.get(n) for n in names], want)

    def test_unsure_folders_stay_unread(self):
        for names in (["Movie 2.mkv"],                                 # a lone file
                      ["Show 2 Movie.mkv", "Show 2 Movie Extras.mkv"],  # the same number twice
                      ["Show - 12.5.mkv", "Show - 13.5.mkv"],           # recaps
                      ["A.mkv", "B.mkv"]):
            with self.subTest(names=names):
                self.assertEqual(library.folder_numbers(names), {})

    def test_files_without_a_number_are_left_out(self):
        self.assertEqual(library.folder_numbers(["Show 05.mkv", "Show 06.mkv", "Show NCOP.mkv"]),
                         {"Show 05.mkv": 5, "Show 06.mkv": 6})

    def test_two_versions_of_one_episode_in_a_bare_folder_still_read(self):
        """S6-5: adding a second quality copy of one episode must not un-read the whole folder."""
        names = [f"[G] Show {i:02d} [1080p].mkv" for i in range(1, 5)] + ["[G] Show 03 [720p].mkv"]
        got = library.folder_numbers(names)
        self.assertEqual(got["[G] Show 03 [1080p].mkv"], 3)
        self.assertEqual(got["[G] Show 03 [720p].mkv"], 3)
        self.assertEqual(got["[G] Show 04 [1080p].mkv"], 4)
        # Two versions of a lone file (only one distinct number) still stay unread.
        self.assertEqual(library.folder_numbers(["Movie 2 [1080p].mkv", "Movie 2 [720p].mkv"]), {})


class GuessTests(unittest.TestCase):
    def library(self, files, folder="Show/Season 1"):
        base = support.TMP / "epnums" / self.id()
        lib = base / "library"
        (lib / folder).mkdir(parents=True, exist_ok=True)
        for f in files:
            (lib / folder / f).touch()
        apply_config(dict(CONFIG, library_root=lib, data_dir=base / "data"))
        config.DATA.mkdir(parents=True, exist_ok=True)
        database.init_db()
        library._scan_memo["sig"] = None
        return library.scan_library()

    def eps(self, scan):
        return [(e["number"], e["rel"].split("/")[-1], bool(e.get("guessed")))
                for e in scan[0]["seasons"][0]["episodes"]]

    def test_named_files_are_not_guessed(self):
        scan = self.library(["[G] Show - 02.mkv", "[G] Show - 03.mkv"])
        self.assertEqual(self.eps(scan), [(2, "[G] Show - 02.mkv", False), (3, "[G] Show - 03.mkv", False)])

    def test_unnamed_files_take_free_numbers_and_are_flagged(self):
        """Mixed folder: the unnumbered file no longer merges into E1 as a
        'version' — it takes the next free number, flagged."""
        scan = self.library(["A.mkv", "Show - 01.mkv", "Show - 02.mkv"])
        self.assertEqual(self.eps(scan), [(1, "Show - 01.mkv", False), (2, "Show - 02.mkv", False), (3, "A.mkv", True)])

    def test_bare_numbers_are_read_across_the_folder(self):
        scan = self.library(["[G] Show 02 [1080p].mkv", "[G] Show 01 [1080p].mkv", "[G] Show NCOP.mkv"])
        self.assertEqual(self.eps(scan), [(1, "[G] Show 01 [1080p].mkv", False), (2, "[G] Show 02 [1080p].mkv", False),
                                          (3, "[G] Show NCOP.mkv", True)])

    def test_bare_numbers_never_take_a_read_number(self):
        scan = self.library(["Show - 01.mkv", "Show 01.mkv", "Show 02.mkv"])
        self.assertEqual(self.eps(scan), [(1, "Show - 01.mkv", False), (2, "Show 01.mkv", True), (3, "Show 02.mkv", True)])

    def test_a_lone_file_is_not_flagged(self):
        scan = self.library(["The Movie.mkv"], folder="Show/Specials")
        self.assertFalse(self.eps(scan)[0][2])

    def test_stored_numbers_win_and_clear_the_flag(self):
        scan = self.library(["b.mkv", "a.mkv"])
        ids = {e["rel"].split("/")[-1]: e["id"] for e in scan[0]["seasons"][0]["episodes"]}
        r = library.set_episode_numbers(scan[0]["id"], {ids["a.mkv"]: 7, ids["b.mkv"]: 3})
        self.assertTrue(r["ok"])
        self.assertEqual(self.eps(library.scan_library()), [(3, "b.mkv", False), (7, "a.mkv", False)])

    def test_a_recap_half_episode_is_its_own_episode(self):
        """'12.5' used to merge into E12 as a version and play in its place."""
        scan = self.library(["Show - 12.mkv", "Show - 12.5.mkv", "Show - 13.mkv"])
        # No number read: a free one, flagged for Needs a look.
        self.assertEqual(self.eps(scan), [(1, "Show - 12.5.mkv", True), (12, "Show - 12.mkv", False),
                                          (13, "Show - 13.mkv", False)])

    def test_one_folder_of_two_seasons_is_two_seasons(self):
        """S02 files in a folder that names no season used to merge into
        S01's episodes as versions."""
        scan = self.library(["Show S01E01.mkv", "Show S01E02.mkv", "Show S02E01.mkv", "Show S02E02.mkv"],
                            folder="Show")
        seasons = [(sea["label"], [(e["number"], e["rel"].split("/")[-1], len(e["files"])) for e in sea["episodes"]])
                   for sea in scan[0]["seasons"]]
        self.assertEqual(seasons, [("Season 1", [(1, "Show S01E01.mkv", 1), (2, "Show S01E02.mkv", 1)]),
                                   ("Season 2", [(1, "Show S02E01.mkv", 1), (2, "Show S02E02.mkv", 1)])])
        self.assertEqual({e["season"] for e in scan[0]["seasons"][1]["episodes"]}, {2})

    def test_one_season_in_a_folder_stays_as_it_was(self):
        """S6-8: an unseasoned folder holding only S02 files reads as Season 2;
        a Season subfolder or a folder whose own title already names a season
        still lets the folder decide."""
        scan = self.library(["Show S02E01.mkv", "Show S02E02.mkv"], folder="Show")
        self.assertEqual([sea["label"] for sea in scan[0]["seasons"]], ["Season 2"])
        self.assertEqual({e["season"] for e in scan[0]["seasons"][0]["episodes"]}, {2})
        # Folder title already says Season 2: stay Season 1 so resolve_match doesn't hop to S3.
        scan = self.library(["Show S02E01.mkv", "Show S02E02.mkv"], folder="Show Season 2")
        s2_folder = next(s for s in scan if s["title"] == "Show Season 2")
        self.assertEqual([sea["label"] for sea in s2_folder["seasons"]], ["Season 1"])
        scan = self.library(["Other S01E01.mkv", "Other S02E01.mkv"], folder="Other/Season 3")
        other = next(s for s in scan if s["title"] == "Other")
        self.assertEqual([sea["label"] for sea in other["seasons"]], ["Season 3"])

    def test_a_folder_that_is_a_later_season_shows_that_number(self):
        """"Blue Box Season 2" read S1E2 everywhere. Its season stays 1 for
        matching; the number shown is the folder's own."""
        for folder, shown in (("Box Season 2", 2), ("Box 3rd Season", 3), ("Box S2", 2), ("Box", None), ("Box Season 1", None), ("Box 2", None)):
            with self.subTest(folder):
                scan = self.library(["Box Episode 1.mp4", "Box Episode 2.mp4"], folder=folder)
                sea = next(s for s in scan if s["title"] == folder)["seasons"][0]
                self.assertEqual((sea["season"], sea["label"], sea.get("shown")), (1, "Season 1", shown))
                n = shown or 1
                self.assertEqual(library.ep_label(sea, sea["episodes"][1]), f"S{n}E2")
                self.assertEqual(streaming.session_label(sea, sea["episodes"][1]), f"S{n} · E2")
        scan = self.library(["Box S01E01.mkv", "Box S02E01.mkv"], folder="Two Season 2")
        self.assertFalse(any("shown" in x for x in next(s for s in scan if s["title"] == "Two Season 2")["seasons"]))

    def test_subsplease_sequels_in_one_folder_split_into_seasons(self):
        """S6-4: 'Show S2 - 01' and 'Show 2nd Season - 01' split out of Season 1."""
        scan = self.library([
            "[SubsPlease] Show - 01 (1080p).mkv", "[SubsPlease] Show - 02 (1080p).mkv",
            "[SubsPlease] Show S2 - 01 (1080p).mkv", "[SubsPlease] Show S2 - 02 (1080p).mkv",
        ], folder="Show")
        self.assertEqual(
            [(sea["label"], [e["number"] for e in sea["episodes"]], [len(e["files"]) for e in sea["episodes"]])
             for sea in scan[0]["seasons"]],
            [("Season 1", [1, 2], [1, 1]), ("Season 2", [1, 2], [1, 1])],
        )
        scan2 = self.library([
            "[G] Re Zero - 01 [1080p].mkv", "[G] Re Zero 2nd Season - 01 [1080p].mkv",
        ], folder="Re Zero")
        rz = next(s for s in scan2 if s["title"] == "Re Zero")
        self.assertEqual([sea["label"] for sea in rz["seasons"]], ["Season 1", "Season 2"])
        # 'Season 2' inside an episode title (after the episode number) never splits seasons.
        scan3 = self.library(["Show - 01.mkv", "Show - 02 - Season 2 Preview.mkv"], folder="Show3")
        s3 = next(s for s in scan3 if s["title"] == "Show3")
        self.assertEqual([sea["label"] for sea in s3["seasons"]], ["Season 1"])

    def test_downloaded_half_episode_does_not_merge_into_whole_episode(self):
        """S6-2: ani-cli's 'Show Episode 12.5.mp4' stays guessed instead of taking over E12."""
        scan = self.library(["Show Episode 12.mp4", "Show Episode 12.5.mp4", "Show Episode 13.mp4"])
        self.assertEqual(self.eps(scan), [(1, "Show Episode 12.5.mp4", True), (12, "Show Episode 12.mp4", False),
                                          (13, "Show Episode 13.mp4", False)])

    def test_bare_number_folder_with_two_versions_merges_only_that_episode(self):
        """S6-5: one duplicate quality copy merges into E2 instead of guessing the folder."""
        scan = self.library(["[G] Show 01 [1080p].mkv", "[G] Show 02 [1080p].mkv",
                             "[G] Show 02 [720p].mkv", "[G] Show 03 [1080p].mkv"])
        sea = scan[0]["seasons"][0]
        self.assertEqual([(e["number"], len(e["files"]), bool(e.get("guessed"))) for e in sea["episodes"]],
                         [(1, 1, False), (2, 2, False), (3, 1, False)])

    def test_films_loose_in_a_movies_folder_are_one_movie_each(self):
        """Not one "Movies Movie" holding every film as an episode."""
        scan = self.library(["Your Name (2016).mkv", "A Silent Voice.mkv"], folder="Movies")
        self.assertEqual(sorted((s["title"], s["kind"], s["path"], len(list(library.eps_of(s)))) for s in scan),
                         [("A Silent Voice", "movie", "Movies/A Silent Voice.mkv", 1),
                          ("Your Name (2016)", "movie", "Movies/Your Name (2016).mkv", 1)])
        # A film in its own folder is as before.
        scan = self.library(["Film.mkv"], folder="Movies/Weathering With You")
        self.assertIn(("Weathering With You", "Movies/Weathering With You"), [(s["title"], s["path"]) for s in scan])

    def test_duplicate_numbers_are_refused(self):
        scan = self.library(["b.mkv", "a.mkv"])
        ids = [e["id"] for e in scan[0]["seasons"][0]["episodes"]]
        r = library.set_episode_numbers(scan[0]["id"], {ids[0]: 4, ids[1]: 4})
        self.assertIn("can't both be episode 4", r["error"])


if __name__ == "__main__":
    unittest.main()
