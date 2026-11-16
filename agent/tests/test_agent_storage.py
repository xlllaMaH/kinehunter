from pathlib import Path

import pytest
from agent.storage import CleanupReport, StoragePathError, cleanup_partials, item_paths


def test_the_path_is_built_from_the_id_in_buckets_of_a_million(tmp_path: Path) -> None:
    paths = item_paths(tmp_path, 1_234_567)
    base = tmp_path.resolve()
    assert paths.directory == base / "1" / "1234567"
    assert paths.video == paths.directory / "video.mp4"
    assert paths.part == paths.directory / "video.mp4.part"
    assert paths.metadata == paths.directory / "metadata.json"
    assert paths.relative_video == "1/1234567/video.mp4"


def test_small_ids_go_to_bucket_zero(tmp_path: Path) -> None:
    assert item_paths(tmp_path, 0).relative_video == "0/0/video.mp4"
    assert item_paths(tmp_path, 999_999).relative_video == "0/999999/video.mp4"
    assert item_paths(tmp_path, 1_000_000).relative_video == "1/1000000/video.mp4"


@pytest.mark.parametrize("bad", [-1, True, "../x", 1.5, None])
def test_an_id_that_is_not_a_plain_non_negative_int_is_refused(tmp_path: Path, bad: object) -> None:
    with pytest.raises(StoragePathError):
        item_paths(tmp_path, bad)  # type: ignore[arg-type]


def test_a_title_with_dots_never_reaches_the_path(tmp_path: Path) -> None:
    # название видео вообще не участвует в пути: даже «../../etc» остаётся только данными
    title = "../../etc/passwd"
    paths = item_paths(tmp_path, 42)
    assert title not in str(paths.directory)
    assert paths.directory.is_relative_to(tmp_path.resolve())


def test_a_symlink_out_of_the_storage_is_refused(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    outside = tmp_path / "outside"
    storage.mkdir()
    outside.mkdir()
    try:
        (storage / "0").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    with pytest.raises(StoragePathError):
        item_paths(storage, 7)


# --- уборка недокачанного при старте (5.21) -------------------------------------------------


def make_item_dir(root: Path, external_id: int, **files: bytes) -> Path:
    directory = root / str(external_id // 1_000_000) / str(external_id)
    directory.mkdir(parents=True)
    for name, data in files.items():
        (directory / name.replace("__", ".")).write_bytes(data)
    return directory


def test_unfinished_files_are_removed_and_their_size_is_reported(tmp_path: Path) -> None:
    directory = make_item_dir(
        tmp_path,
        42,
        video__mp4__part=b"a" * 100,
        video__track__part=b"b" * 200,
        audio__track__part=b"c" * 50,
        metadata__json__tmp=b"{}",
    )
    report = cleanup_partials(tmp_path)
    assert (report.files, report.bytes, report.dirs) == (4, 352, 1)
    assert not directory.exists()  # каталог опустел и убран


def test_finished_videos_and_their_metadata_are_never_touched(tmp_path: Path) -> None:
    directory = make_item_dir(
        tmp_path, 7, video__mp4=b"done", metadata__json=b"{}", video__mp4__part=b"half"
    )
    report = cleanup_partials(tmp_path)
    assert (report.files, report.dirs) == (1, 0)
    assert sorted(p.name for p in directory.iterdir()) == ["metadata.json", "video.mp4"]


def test_only_numeric_directories_and_known_names_are_cleaned(tmp_path: Path) -> None:
    stranger = tmp_path / "notes"
    stranger.mkdir()
    (stranger / "video.mp4.part").write_bytes(b"not ours")
    other = make_item_dir(tmp_path, 9, readme__txt=b"keep", video__mp4__part=b"x")
    weird = tmp_path / "1" / "abc"
    weird.mkdir(parents=True)
    (weird / "video.mp4.part").write_bytes(b"not an id directory")
    cleanup_partials(tmp_path)
    assert (stranger / "video.mp4.part").exists()
    assert (weird / "video.mp4.part").exists()
    assert (other / "readme.txt").exists()
    assert not (other / "video.mp4.part").exists()


def test_a_symlink_is_not_followed_or_removed(tmp_path: Path) -> None:
    target = tmp_path / "outside.bin"
    target.write_bytes(b"precious")
    directory = make_item_dir(tmp_path / "storage", 5)
    try:
        (directory / "video.mp4.part").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")
    report = cleanup_partials(tmp_path / "storage")
    assert report.files == 0
    assert target.read_bytes() == b"precious"


def test_a_missing_or_empty_storage_is_fine(tmp_path: Path) -> None:
    assert cleanup_partials(tmp_path / "nowhere") == CleanupReport()
    assert cleanup_partials(tmp_path) == CleanupReport()


def test_several_items_across_buckets_are_cleaned_in_one_pass(tmp_path: Path) -> None:
    for external_id in (1, 999_999, 1_000_000, 200_810_246):
        make_item_dir(tmp_path, external_id, video__mp4__part=b"12345")
    report = cleanup_partials(tmp_path)
    assert (report.files, report.bytes, report.dirs) == (4, 20, 4)


def test_a_second_pass_finds_nothing(tmp_path: Path) -> None:
    make_item_dir(tmp_path, 3, video__mp4__part=b"x")
    cleanup_partials(tmp_path)
    assert cleanup_partials(tmp_path) == CleanupReport()
