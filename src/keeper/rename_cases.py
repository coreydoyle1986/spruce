"""Tricky filenames for the Rename pipeline. No network and no API key."""

from pathlib import Path

# Each case is parsed without TMDB. The live script adds the real lookup.
CASES = [
    {"file": "The.Matrix.1999.1080p.BluRay.x264-YTS.mkv", "kind": "movie", "title": "The Matrix", "year": 1999},
    {"file": "Inception.2010.720p.WEB-DL.mkv", "kind": "movie", "title": "Inception", "year": 2010},
    {"file": "The.Office.US.S01E01.mkv", "kind": "tv", "title": "The Office US", "season": 1, "episode": 1},
    {"file": "Breaking.Bad.S01E01.Pilot.mkv", "kind": "tv", "title": "Breaking Bad", "season": 1, "episode": 1},
    {"file": "Show.Name.1x01.mkv", "kind": "tv", "title": "Show Name", "season": 1, "episode": 1, "review_folder": True},
    {"file": "The.Daily.Show.2024.03.15.720p.mkv", "kind": "tv", "title": "The Daily Show", "air_date": "2024-03-15"},
    {"file": "The.Thing.1982.1080p.BluRay.mkv", "kind": "movie", "title": "The Thing", "year": 1982},
    {"file": "The.Thing.2011.mkv", "kind": "movie", "title": "The Thing", "year": 2011},
    {"file": "Amelie.2001.mkv", "kind": "movie", "title": "Amelie", "year": 2001},
    {"file": "Spirited.Away.2001.mkv", "kind": "movie", "title": "Spirited Away", "year": 2001},
    {"file": "Le.Fabuleux.Destin.d.Amelie.Poulain.2001.mkv", "kind": "movie", "title": "Le Fabuleux Destin d Amelie Poulain", "year": 2001},
    {"file": "Attack.on.Titan.E01.mkv", "kind": "tv", "title": "Attack on Titan", "episode": 1, "absolute": True},
    {"file": "One.Piece.104.mkv", "kind": "tv", "title": "One Piece", "episode": 104, "absolute": True},
    {"file": "[SubsPlease] Frieren - 12 [1080p].mkv", "kind": "tv", "title": "Frieren", "episode": 12, "absolute": True},
    {"file": "Show.Name.S00E01.mkv", "kind": "tv", "title": "Show Name", "season": 0, "episode": 1, "review_folder": True},
    {"file": "Doctor.Who.S00E12.mkv", "kind": "tv", "title": "Doctor Who", "season": 0, "episode": 12},
    {"file": "Show.Name.S01E01E02.mkv", "kind": "tv", "title": "Show Name", "season": 1, "episode": 1, "episode_end": 2, "review_folder": True},
    {"file": "Show.Name.S01E01-E02.mkv", "kind": "tv", "title": "Show Name", "season": 1, "episode": 1, "episode_end": 2, "review_folder": True},
    {"file": "2001.A.Space.Odyssey.1968.mkv", "kind": "movie", "title": "2001 A Space Odyssey", "year": 1968},
    {"file": "1917.2019.mkv", "kind": "movie", "title": "1917", "year": 2019},
    {"file": "Blade.Runner.2049.2017.mkv", "kind": "movie", "title": "Blade Runner 2049", "year": 2017},
    {"file": "S.W.A.T.2017.S01E01.mkv", "kind": "tv", "title": "S.W.A.T.", "year": 2017, "season": 1, "episode": 1},
    {"file": "S.W.A.T.S01E02.mkv", "kind": "tv", "title": "S.W.A.T.", "season": 1, "episode": 2},
    {"file": "M.A.S.H.1970.S01E01.mkv", "kind": "tv", "title": "M.A.S.H.", "year": 1970, "season": 1, "episode": 1},
    {"file": "Will.&.Grace.S02E03.mkv", "kind": "tv", "title": "Will & Grace", "season": 2, "episode": 3},
    {"file": "Law.&.Order.S01E01.mkv", "kind": "tv", "title": "Law & Order", "season": 1, "episode": 1},
    {"file": "Schindler's.List.1993.mkv", "kind": "movie", "title": "Schindler's List", "year": 1993},
    {"file": "Don't.Look.Up.2021.mkv", "kind": "movie", "title": "Don't Look Up", "year": 2021},
    {"file": "Ocean's.Eleven.2001.mkv", "kind": "movie", "title": "Ocean's Eleven", "year": 2001},
    {"file": "Spider-Man.No.Way.Home.2021.mkv", "kind": "movie", "title": "Spider-Man No Way Home", "year": 2021},
    {"file": "The.Mandalorian.S02E01.mkv", "kind": "tv", "title": "The Mandalorian", "season": 2, "episode": 1},
    {"file": "Game.of.Thrones.S08E06.mkv", "kind": "tv", "title": "Game of Thrones", "season": 8, "episode": 6},
    {"file": "Doctor.Who.2005.S01E01.mkv", "kind": "tv", "title": "Doctor Who", "year": 2005, "season": 1, "episode": 1},
    {"file": "Alien.1979.mkv", "kind": "movie", "title": "Alien", "year": 1979},
    {"file": "Aliens.1986.mkv", "kind": "movie", "title": "Aliens", "year": 1986},
    {"file": "The.Batman.2022.mkv", "kind": "movie", "title": "The Batman", "year": 2022},
    {"file": "sample.mkv", "kind": "video"},
    {"file": "trailer.1080p.mkv", "kind": "video"},
    {"file": "clip.1080x1920.mkv", "kind": "video"},
    {"file": "Movie.Name.1999.SAMPLE.mkv", "kind": "video"},
]


def plan_case(filename: str, tmdb=None) -> tuple[str, str, str]:
    from keeper.proposals import _plan_video

    suffix = Path(filename).suffix or ".mkv"
    row = {"relative_path": filename, "extension": suffix, "media_type": "video"}
    return _plan_video(row, Path(filename).name, tmdb)


def needs_review(dest: str, confidence: str) -> str:
    if confidence == "review" or dest.startswith("Needs Review/"):
        return "y"
    return "n"


def planned_rows(tmdb=None) -> list[tuple[str, str, str, str]]:
    planned = []
    for case in CASES:
        dest, _reason, confidence = plan_case(case["file"], tmdb)
        planned.append((case["file"], dest, confidence, needs_review(dest, confidence)))
    return planned
