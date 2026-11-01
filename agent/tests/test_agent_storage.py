from pathlib import Path

import pytest
from agent.storage import StoragePathError, item_paths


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
