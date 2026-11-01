import pytest
from agent.hls import MAX_SEGMENTS, PlaylistError, best_variant, parse_master, parse_media

BASE = "http://mock:8001/abc/master.m3u8"

MASTER = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="audio.m3u8"
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=720000,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1280x720
media.m3u8?quality=720&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=360000,RESOLUTION=640x360
media.m3u8?quality=360&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=1080000,RESOLUTION=1920x1080
# a comment between the tag and the address
/other/media.m3u8?quality=1080
"""


def test_the_master_lists_every_video_variant_with_absolute_addresses() -> None:
    variants = parse_master(MASTER, BASE)
    assert [v.url for v in variants] == [
        "http://mock:8001/abc/media.m3u8?quality=720&type=video",
        "http://mock:8001/abc/media.m3u8?quality=360&type=video",
        "http://mock:8001/other/media.m3u8?quality=1080",
    ]
    assert [v.bandwidth for v in variants] == [720000, 360000, 1080000]


def test_the_best_variant_is_chosen_by_resolution_wherever_it_stands() -> None:
    assert best_variant(parse_master(MASTER, BASE)).url.endswith("quality=1080")
    variants = parse_master(MASTER, BASE)
    assert best_variant(list(reversed(variants))).url.endswith("quality=1080")


def test_without_a_resolution_the_bandwidth_decides() -> None:
    text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\na.m3u8\n"
    text += "#EXT-X-STREAM-INF:BANDWIDTH=900\nb.m3u8\n"
    assert best_variant(parse_master(text, BASE)).url.endswith("/b.m3u8")


def test_a_master_without_variants_is_an_error() -> None:
    with pytest.raises(PlaylistError):
        best_variant(parse_master("#EXTM3U\n#EXT-X-VERSION:6\n", BASE))


def test_a_variant_tag_at_the_end_without_an_address_is_an_error() -> None:
    with pytest.raises(PlaylistError):
        parse_master("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n", BASE)


@pytest.mark.parametrize("text", ["", "<html>no</html>", "#EXT-X-VERSION:6\n"])
def test_something_that_is_not_a_playlist_is_refused(text: str) -> None:
    with pytest.raises(PlaylistError):
        parse_master(text, BASE)
    with pytest.raises(PlaylistError):
        parse_media(text, BASE)


MEDIA = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:4
#EXT-X-PLAYLIST-TYPE:VOD
#EXTINF:4.000,
seg/720/0.ts
#EXTINF:4.000,
seg/720/1.ts
#EXTINF:1.500,
https://cdn.example/x/seg/720/2.ts
#EXT-X-ENDLIST
"""


def test_segments_come_in_order_with_absolute_addresses() -> None:
    assert parse_media(MEDIA, "http://mock:8001/abc/media.m3u8?quality=720") == [
        "http://mock:8001/abc/seg/720/0.ts",
        "http://mock:8001/abc/seg/720/1.ts",
        "https://cdn.example/x/seg/720/2.ts",
    ]


def test_a_media_playlist_without_segments_is_an_error() -> None:
    with pytest.raises(PlaylistError):
        parse_media("#EXTM3U\n#EXT-X-ENDLIST\n", BASE)


def test_an_encrypted_stream_is_refused_and_a_plain_key_tag_is_not() -> None:
    encrypted = MEDIA.replace(
        "#EXTINF:4.000,\nseg/720/0.ts",
        '#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXTINF:4.000,\nseg/720/0.ts',
        1,
    )
    with pytest.raises(PlaylistError, match="encrypted"):
        parse_media(encrypted, BASE)
    plain = encrypted.replace('METHOD=AES-128,URI="k.key"', "METHOD=NONE")
    assert len(parse_media(plain, BASE)) == 3


def test_a_playlist_with_too_many_segments_is_refused() -> None:
    text = "#EXTM3U\n" + "s.ts\n" * (MAX_SEGMENTS + 1)
    with pytest.raises(PlaylistError, match="too many"):
        parse_media(text, BASE)
