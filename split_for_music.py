
#!/usr/bin/env python3
"""Split audio files into configurable Apple Music-friendly parts.

Supports:
- Individual files
- Multiple files
- Recursive folder scanning
- Finder Quick Actions / macOS Shortcuts

Uses FFmpeg stream copy (no re-encoding).
Output parts stay beside their original files.
Original files are deleted only after all parts are published.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple

# ==================== User setting ====================
# Only change this value: final segment size must be strictly smaller than it.
# Unit: decimal MB (1 MB = 1,000,000 bytes).
TARGET_MAX_MB = 200

# The safety limit and initial estimate are calculated automatically:
# 97.5% of the target for temporary chunks, 95% for initial estimation.
MAX_BYTES = TARGET_MAX_MB * 1_000_000
CHUNK_LIMIT_BYTES = MAX_BYTES * 975 // 1000
ESTIMATE_TARGET_BYTES = MAX_BYTES * 95 // 100

if TARGET_MAX_MB <= 0:
    raise ValueError("TARGET_MAX_MB 必须大于 0")

# Audio extensions recognized during folder scanning.
AUDIO_EXTENSIONS = {
    ".aac", ".ac3",
    ".aif", ".aiff", ".aifc",
    ".alac", ".amr", ".ape",
    ".au", ".caf",
    ".dff", ".dsf", ".dts",
    ".flac",
    ".m4a", ".m4b", ".m4p", ".m4r",
    ".mka",
    ".mp2", ".mp3", ".mpa", ".mpc",
    ".oga", ".ogg", ".opus",
    ".ra",
    ".tta",
    ".voc",
    ".wav", ".wave", ".wma", ".wv",
    ".3ga",
}

# Ensure common Homebrew paths are available.
os.environ["PATH"] = ":".join(
    [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        os.environ.get("PATH", ""),
    ]
)


def find_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(
            f"找不到 {name}。请先在终端执行：brew install ffmpeg"
        )
    return path


def collect_audio_files(
    raw_paths: List[str],
) -> Tuple[List[Path], int]:
    """Collect files from direct inputs and recursively scanned folders."""

    collected: List[Path] = []
    seen = set()
    invalid = 0

    def add_file(path: Path) -> None:
        key = os.path.normcase(os.path.abspath(str(path)))

        if key not in seen:
            seen.add(key)
            collected.append(path)

    for raw_path in raw_paths:
        selected = Path(raw_path).expanduser()

        if not selected.exists():
            print(f"输入路径不存在，跳过：{selected}")
            invalid += 1
            continue

        # Individual files retain the original behavior:
        # they can be passed directly regardless of extension.
        if selected.is_file():
            add_file(selected)
            continue

        if selected.is_dir():
            print(f"\n扫描文件夹：{selected}")

            folder_files: List[Path] = []

            for current, dirs, filenames in os.walk(
                selected,
                followlinks=False,
            ):
                # Ignore our own temporary working directories.
                dirs[:] = sorted(
                    d for d in dirs
                    if d != ".working"
                    and "_AppleMusic分段_处理中" not in d
                )

                for filename in sorted(filenames):
                    candidate = Path(current) / filename

                    # Do not follow symbolic links during folder scanning.
                    if candidate.is_symlink():
                        continue

                    if (
                        candidate.is_file()
                        and candidate.suffix.lower() in AUDIO_EXTENSIONS
                    ):
                        folder_files.append(candidate)

            before = len(collected)

            for candidate in folder_files:
                add_file(candidate)

            added = len(collected) - before

            print(
                f"找到 {len(folder_files)} 个音频文件，"
                f"新增 {added} 个待处理文件。"
            )

            continue

        print(f"不是有效的文件或文件夹，跳过：{selected}")
        invalid += 1

    return collected, invalid


def run_probe(
    ffprobe: str,
    source: Path,
) -> Tuple[float, int, str]:

    cmd = [
        ffprobe,
        "-v", "error",
        "-show_entries",
        "format=duration:format_tags=title:stream=codec_type",
        "-of", "json",
        str(source),
    ]

    result = subprocess.run(cmd, text=True, capture_output=True)

    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or "FFprobe 无法读取该文件"
        )

    try:
        info = json.loads(result.stdout)
        duration = float(info["format"]["duration"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise RuntimeError(
            "无法读取音频时长；文件可能不完整或格式不受支持"
        )

    if not any(
        s.get("codec_type") == "audio"
        for s in info.get("streams", [])
    ):
        raise RuntimeError("文件中没有可识别的音频流")

    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("音频时长无效")

    title = (
        info.get("format", {}).get("tags", {}).get("title")
        or source.stem
    )

    return duration, source.stat().st_size, title


def unique_output_dir(source: Path) -> Path:
    """Create a hidden temporary directory beside the source file."""

    base = source.parent / f".{source.stem}_AppleMusic分段_处理中"
    candidate = base
    number = 2

    while candidate.exists():
        candidate = source.parent / (
            f".{source.stem}_AppleMusic分段_处理中_{number}"
        )
        number += 1

    candidate.mkdir(parents=True)
    return candidate


def split_one(
    ffmpeg: str,
    source: Path,
    duration: float,
    source_title: str,
    output_dir: Path,
) -> List[Path]:

    extension = source.suffix or ".m4a"
    temp_dir = output_dir / ".working"
    temp_dir.mkdir()
    counter = 0

    def make_piece(
        start: float,
        end: float,
        depth: int = 0,
    ) -> List[Path]:

        nonlocal counter
        counter += 1

        temp_path = temp_dir / f"piece_{counter:05d}{extension}"
        length = end - start

        if length <= 0.05:
            raise RuntimeError("分段时间过短，无法安全继续细分")

        input_seek = max(0.0, start - 1.0)
        output_seek = start - input_seek

        cmd = [
            ffmpeg,
            "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{input_seek:.6f}",
            "-i", str(source),
            "-ss", f"{output_seek:.6f}",
            "-t", f"{length:.6f}",
            "-map", "0:a",
            "-map_metadata", "0",
            "-map_chapters", "-1",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            str(temp_path),
        ]

        result = subprocess.run(cmd, text=True, capture_output=True)

        if (
            result.returncode != 0
            or not temp_path.exists()
            or temp_path.stat().st_size == 0
        ):
            temp_path.unlink(missing_ok=True)
            details = (
                result.stderr.strip()
                or "FFmpeg 没有生成有效输出文件"
            )
            raise RuntimeError(
                f"FFmpeg 分段失败（{start:.2f}s–{end:.2f}s）：\n"
                f"{details}"
            )

        actual_size = temp_path.stat().st_size

        if actual_size < CHUNK_LIMIT_BYTES:
            return [temp_path]

        # Oversized chunk: recursively split into two pieces.
        temp_path.unlink(missing_ok=True)

        if depth >= 20:
            raise RuntimeError(
                "文件码率异常，自动细分达到安全上限仍无法满足限制"
            )

        middle = (start + end) / 2.0

        return (
            make_piece(start, middle, depth + 1)
            + make_piece(middle, end, depth + 1)
        )

    part_count = max(
        2,
        math.ceil(source.stat().st_size / ESTIMATE_TARGET_BYTES),
    )

    results: List[Path] = []

    try:
        for index in range(part_count):
            start = duration * index / part_count
            end = duration * (index + 1) / part_count
            results.extend(make_piece(start, end))

        # Restore metadata and cover art for every part.
        final_paths: List[Path] = []
        total = len(results)

        for index, temp_path in enumerate(results, start=1):

            final_path = (
                output_dir / f"{source.stem}_{index:03d}{extension}"
            )

            tagged_title = f"{source_title}（分段 {index}/{total}）"

            tag_cmd = [
                ffmpeg,
                "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(temp_path),
                "-i", str(source),
                "-map", "0:a",
                "-map", "1:v:disp:attached_pic?",
                "-c", "copy",
                "-map_metadata", "1",
                "-disposition:v:0", "attached_pic",
                "-metadata", f"title={tagged_title}",
                "-map_chapters", "-1",
                str(final_path),
            ]

            tagged = subprocess.run(
                tag_cmd,
                text=True,
                capture_output=True,
            )

            if (
                tagged.returncode != 0
                or not final_path.exists()
                or final_path.stat().st_size == 0
            ):
                details = (
                    tagged.stderr.strip()
                    or "无法写入分段标题标签"
                )
                raise RuntimeError(
                    f"写入第 {index} 段标题失败：\n{details}"
                )

            final_size = final_path.stat().st_size

            if final_size >= MAX_BYTES:
                raise RuntimeError(
                    f"第 {index} 段在写入标签后达到 "
                    f"{format_size(final_size)}，超过 400 MB 限制"
                )

            final_paths.append(final_path)

        shutil.rmtree(temp_dir, ignore_errors=True)
        return final_paths

    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def format_size(size: int) -> str:
    return f"{size / 1_000_000:.2f} MB"


def process_file(
    ffmpeg: str,
    ffprobe: str,
    raw_path: str,
) -> bool:

    source = Path(raw_path).expanduser()

    print(f"\n{'=' * 68}\n文件：{source}")

    if not source.exists() or not source.is_file():
        print("错误：找不到文件，跳过。")
        return False

    try:
        duration, size, source_title = run_probe(ffprobe, source)

        print(
            f"原始大小：{format_size(size)}"
            f" | 时长：{duration / 60:.2f} 分钟"
        )

        # Files already below 400 MB remain untouched.
        if size < MAX_BYTES:
            print("已经小于 400 MB，无需分割。")
            return True

        # Generate everything inside a hidden temporary directory.
        output_dir = unique_output_dir(source)

        try:
            pieces = split_one(
                ffmpeg,
                source,
                duration,
                source_title,
                output_dir,
            )

            # Final files will be placed beside the original.
            destinations = [
                source.parent / piece.name
                for piece in pieces
            ]

            # Never overwrite existing files.
            conflicts = [
                path for path in destinations
                if path.exists()
            ]

            if conflicts:
                names = "\n".join(str(path) for path in conflicts)
                raise RuntimeError(
                    "发现同名分段文件，为避免覆盖旧文件，"
                    "本次操作已取消，原文件保留：\n"
                    f"{names}"
                )

            # Publish all parts using hard links.
            # The staging directory is on the same volume.
            published: List[Path] = []

            try:
                for piece, destination in zip(
                    pieces, destinations
                ):
                    os.link(piece, destination)
                    published.append(destination)

                # Delete the original only after every part
                # has been successfully published.
                source.unlink()

            except Exception:
                # Roll back published parts if anything fails.
                for destination in published:
                    destination.unlink(missing_ok=True)
                raise

            # Remove the hidden staging directory.
            shutil.rmtree(output_dir, ignore_errors=True)

        except Exception:
            shutil.rmtree(output_dir, ignore_errors=True)
            raise

        print(f"完成：共生成 {len(destinations)} 段")

        for piece in destinations:
            print(
                f"  {piece.name} — "
                f"{format_size(piece.stat().st_size)}"
            )

        print(f"输出位置：{source.parent}")
        print("原始文件已删除。")

        return True

    except Exception as exc:
        print(f"处理失败：{exc}")
        return False


def main() -> int:

    if len(sys.argv) < 2:
        print(
            "用法：python3 split_for_apple_music.py "
            "文件或文件夹1 [文件或文件夹2 ...]"
        )
        print(
            "支持直接选择文件、多个文件或文件夹递归扫描。"
        )
        return 2

    # Collect all inputs BEFORE processing.
    # Newly generated segments will not be scanned again.
    files, invalid_inputs = collect_audio_files(sys.argv[1:])

    if not files:
        print("\n没有找到可处理的音频文件。")
        return 1 if invalid_inputs else 0

    print(f"\n共收集到 {len(files)} 个待检查文件。")

    try:
        ffmpeg = find_tool("ffmpeg")
        ffprobe = find_tool("ffprobe")

    except RuntimeError as exc:
        print(exc)
        return 2

    success = 0

    for raw_path in files:
        if process_file(ffmpeg, ffprobe, str(raw_path)):
            success += 1

    failed = len(files) - success + invalid_inputs

    print(
        f"\n全部处理结束：成功/跳过 {success} 个，"
        f"处理失败 {len(files) - success} 个，"
        f"输入路径错误 {invalid_inputs} 个。"
    )

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
