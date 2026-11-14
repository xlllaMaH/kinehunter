import pytest
from agent.hls import (
    MAX_SEGMENTS,
    Piece,
    PlaylistError,
    best_variant,
    choose_audio,
    parse_master,
    parse_master_full,
    parse_media,
    parse_media_playlist,
    plan_fetches,
)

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


# --- форма настоящего сайта: звук отдельно, fMP4 с диапазонами -------------------------------

REAL_MASTER = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio/mp4a",NAME="Russian",LANGUAGE="ru",URI="media.m3u8?quality=360&type=audio&lang=ru"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio/mp4a",NAME="English",DEFAULT=YES,LANGUAGE="en",URI="media.m3u8?quality=360&type=audio&lang=en"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="auto",URI="subs.m3u8"
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=960896,RESOLUTION=640x360,AUDIO="audio/mp4a"
media.m3u8?quality=360&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=3206568,RESOLUTION=1280x720,AUDIO="audio/mp4a"
media.m3u8?quality=720&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=5043112,RESOLUTION=1920x1080,AUDIO="audio/mp4a"
media.m3u8?quality=1080&type=video
"""


def test_the_master_gives_heights_and_the_audio_group() -> None:
    master = parse_master_full(REAL_MASTER, BASE)
    assert [v.height for v in master.variants] == [360, 720, 1080]
    assert {v.audio_group for v in master.variants} == {"audio/mp4a"}
    assert [(t.language, t.default) for t in master.audio] == [("ru", False), ("en", True)]


def test_the_quality_cap_picks_the_best_that_fits() -> None:
    variants = parse_master(REAL_MASTER, BASE)
    assert best_variant(variants).height == 1080
    assert best_variant(variants, 1080).height == 1080
    assert best_variant(variants, 720).height == 720
    assert best_variant(variants, 500).height == 360
    assert best_variant(variants, 100).height == 360  # всё выше потолка: берём самое низкое


def test_the_default_audio_wins_over_the_first_one_and_no_group_means_no_audio() -> None:
    master = parse_master_full(REAL_MASTER, BASE)
    track = choose_audio(master, master.variants[0])
    assert track is not None and track.language == "en"
    plain = parse_master_full(MASTER, BASE)
    assert choose_audio(plain, plain.variants[0]) is None


CDN = "https://edge-ams-1.kinescopecdn.net/x/360p.mp4"
FMP4 = f"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MAP:URI="{CDN}",BYTERANGE="794@0"
#EXTINF:4,
#EXT-X-BYTERANGE:1000@794
{CDN}?kcd=A
#EXTINF:4,
#EXT-X-BYTERANGE:2000
{CDN}?kcd=A
#EXTINF:4,
#EXT-X-BYTERANGE:3000@3794
{CDN}?kcd=A
#EXTINF:4,
#EXT-X-BYTERANGE:500@6794
{CDN}?kcd=B
#EXT-X-ENDLIST
"""


def test_byte_ranges_are_parsed_and_a_missing_offset_follows_the_previous() -> None:
    playlist = parse_media_playlist(FMP4, BASE)
    assert playlist.init == Piece(CDN, 0, 794)
    assert [(p.start, p.length) for p in playlist.pieces] == [
        (794, 1000),
        (1794, 2000),
        (3794, 3000),
        (6794, 500),
    ]


def ranges(block_bytes: int) -> list[tuple[str, int | None, int | None]]:
    fetches = plan_fetches(parse_media_playlist(FMP4, BASE), block_bytes=block_bytes)
    return [
        (f.url.rsplit("kcd=", 1)[-1] if "kcd=" in f.url else "init", f.start, f.end)
        for f in fetches
    ]


def test_contiguous_pieces_of_one_address_are_merged_into_blocks() -> None:
    # запрос за init отдельный, адрес с другим токеном (kcd=B) в общий запрос не сливается
    assert ranges(10_000) == [("init", 0, 793), ("A", 794, 6793), ("B", 6794, 7293)]


def test_the_block_size_limits_a_merged_request() -> None:
    assert ranges(3000) == [
        ("init", 0, 793),
        ("A", 794, 3793),  # 1000 + 2000 байт влезли в блок
        ("A", 3794, 6793),  # следующий кусок начал новый блок
        ("B", 6794, 7293),
    ]


def test_whole_file_segments_stay_separate_requests_without_a_range() -> None:
    fetches = plan_fetches(parse_media_playlist(MEDIA, BASE))
    assert [f.start for f in fetches] == [None, None, None]
    assert all(f.expected is None for f in fetches)


@pytest.mark.parametrize(
    "line", ["#EXT-X-BYTERANGE:abc", "#EXT-X-BYTERANGE:0@5", "#EXT-X-BYTERANGE:-5@1"]
)
def test_a_malformed_byte_range_is_refused(line: str) -> None:
    text = f"#EXTM3U\n{line}\nhttp://mock/x.mp4\n"
    with pytest.raises(PlaylistError):
        parse_media_playlist(text, BASE)


def test_a_byte_range_without_an_offset_at_the_very_start_is_refused() -> None:
    with pytest.raises(PlaylistError, match="nothing to follow"):
        parse_media_playlist("#EXTM3U\n#EXT-X-BYTERANGE:10\nhttp://mock/x.mp4\n", BASE)
