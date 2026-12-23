"""Reading a feed's document (docs/NEWS.md): the three kinds of feed, and what is refused
before a parser sees it."""

from datetime import UTC, datetime

import pytest

from core.news.rss import MAX_ENTRIES, Entry, NotAFeedError, parse

WHEN = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>A feed</title><link>https://a.example/</link>
<item><title>First &amp; foremost</title><link>https://a.example/1</link>
<description><![CDATA[<p>Under <b>it</b>.</p>]]></description>
<pubDate>Tue, 22 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>No date</title><link>https://a.example/2</link></item>
</channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><title>A feed</title>
<entry><title type="html">An entry</title><link rel="self" href="https://a.example/self"/>
<link href="https://a.example/3"/><summary>Short.</summary>
<updated>2026-12-22T10:00:00Z</updated></entry></feed>"""
RDF = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<item rdf:about="https://a.example/4"><title>A paper</title><link>https://a.example/4</link>
<dc:date>2026-12-22T10:00:00</dc:date></item></rdf:RDF>"""


def test_an_rss_feed_gives_its_items_in_its_order_as_they_are_written() -> None:
    assert parse(RSS) == [
        Entry("First & foremost", "<p>Under <b>it</b>.</p>", "https://a.example/1", WHEN),
        Entry("No date", "", "https://a.example/2", None),
    ]


def test_an_atom_feed_gives_the_address_of_the_article_and_not_its_own() -> None:
    assert parse(ATOM) == [Entry("An entry", "Short.", "https://a.example/3", WHEN)]


def test_the_older_kind_of_rss_is_read_and_a_date_without_a_zone_is_utc() -> None:
    assert parse(RDF) == [Entry("A paper", "", "https://a.example/4", WHEN)]


def test_a_journals_own_name_for_a_date_is_read() -> None:
    feed = b"""<rss xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"><channel>
<item><title>A paper</title><prism:publicationDate>2026-12-22T10:00:00Z</prism:publicationDate>
</item></channel></rss>"""
    assert parse(feed)[0].published == WHEN


def test_a_date_broken_over_lines_is_read() -> None:
    """As Science writes its own."""
    feed = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<item rdf:about="https://a.example/5"><title>A paper</title><dc:date>2026-12-22
T10:00:00
Z</dc:date></item></rdf:RDF>"""
    assert parse(feed)[0].published == WHEN


def test_the_items_own_title_is_the_headline_wherever_another_vocabularys_stands() -> None:
    feed = b"""<rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>
<media:title>Politics</media:title><media:description>A picture</media:description>
<title>Parliament passes the budget</title><description>By two votes.</description>
</item></channel></rss>"""
    (one,) = parse(feed)
    assert (one.title, one.summary) == ("Parliament passes the budget", "By two votes.")


def test_a_few_plain_encodings_are_read() -> None:
    latin = '<?xml version="1.0" encoding="ISO-8859-1"?><rss><channel><item>'
    latin += "<title>Caf\u00e9</title></item></channel></rss>"
    assert parse(latin.encode("iso-8859-1"))[0].title == "Caf\u00e9"
    marked = b"\xef\xbb\xbf" + RSS
    assert len(parse(marked)) == 2


@pytest.mark.parametrize(
    ("body", "why"),
    [
        # Entities are how a small document becomes a very large one.
        (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss>&a;</rss>', "entities"),
        # An encoding in which the search for them could be hidden from.
        ('<?xml version="1.0" encoding="utf-16"?><rss/>'.encode("utf-16"), "encoding"),
        (b'<?xml version="1.0" encoding="cp037"?><rss/>', "encoding"),
        (b"<html><body>Not found</body></html>", "not_a_feed"),
        (b"<rss><channel><item>", "not_xml"),
        (b"", "not_xml"),
    ],
)
def test_what_is_no_feed_is_refused_with_a_fixed_word(body: bytes, why: str) -> None:
    with pytest.raises(NotAFeedError, match=f"^{why}$"):
        parse(body)


def test_only_so_many_items_are_read() -> None:
    many = "<rss><channel>" + "<item><title>x</title></item>" * (MAX_ENTRIES + 50)
    assert len(parse((many + "</channel></rss>").encode())) == MAX_ENTRIES


def test_a_date_nobody_can_read_is_no_date() -> None:
    odd = b"<rss><channel><item><title>x</title><pubDate>soon</pubDate></item></channel></rss>"
    assert parse(odd)[0].published is None
