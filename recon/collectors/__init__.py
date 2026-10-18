"""Collectors fetch data from one source and return a plain dict.

Every collector returns the same shape so the renderer never needs to know
which source the data came from:

{
    "domain": "dell.com",
    "found": bool,
    "source": {
        "name": "Wikidata",
        "url": "https://query.wikidata.org/sparql",
        "retrieved_at": "2026-10-17T20:15:00Z",   # UTC, ISO 8601
    },
    "record": {                                   # None when found is False
        "id": "Q123",
        "name": str,
        "description": str | None,
        "type": {"ownership": "Public" | "Private/Unknown",
                 "instance_of": [str], "exchanges": [str]},
        "industry": [str],
        "founded": str | None,
        "headquarters": [str],
        "key_people": [{"name": str, "role": str, "url": str | None}],
        "links": [{"label": str, "url": str}],
    },
    "other_matches": [{"id": str, "name": str, "url": str}],
}
"""


class CollectorError(RuntimeError):
    """A source could not be queried (network, HTTP, parse failure).

    "No match" is NOT an error; collectors return found=False for that.
    """
