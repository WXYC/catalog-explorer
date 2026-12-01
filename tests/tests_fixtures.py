"""A small library.db with the same tables as the published asset, for tests."""

import sqlite3
from pathlib import Path

ROWS = [
    ("Stereolab", "Aluminum Tunes", "Rock"),
    ("Juana Molina", "DOGA", "Rock"),
    ("Jessica Pratt", "On Your Own Love Again", "Rock"),
]


def make_library_db(path: Path, *, rows: int = 3, drop: str | None = None) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE library (id INTEGER PRIMARY KEY, artist TEXT, title TEXT, genre TEXT)")
    conn.execute(
        "CREATE TABLE compilation_track_artist (library_release_id INTEGER, artist_name TEXT, track_title TEXT)"
    )
    conn.execute("CREATE TABLE streaming_links (library_id INTEGER, spotify_url TEXT, bandcamp_url TEXT)")
    for i in range(rows):
        artist, title, genre = ROWS[i % len(ROWS)]
        conn.execute("INSERT INTO library (artist, title, genre) VALUES (?, ?, ?)", (artist, title, genre))
    if drop:
        conn.execute(f"DROP TABLE {drop}")
    conn.commit()
    conn.close()
    return path
