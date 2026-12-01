#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通用 PNG 宽高篡改检测与恢复工具。

核心检测点：
    1. IHDR 声明的宽高是否与 IDAT 解压后的扫描行长度一致；
    2. 在剩余数据中枚举能够完整解释压缩流的合法宽高；
    3. 每个候选几何都必须满足 PNG 行首滤波类型为 0~4。

工具只修改 IHDR 中的宽高并重算 IHDR CRC，其他分块和像素流保持不变。
仅使用 Python 标准库，无需安装 Pillow。
"""

from __future__ import annotations

import argparse
import math
import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHANNELS = {
    0: 1,  # 灰度
    2: 3,  # RGB
    3: 1,  # 调色板索引
    4: 2,  # 灰度 + Alpha
    6: 4,  # RGBA
}
VALID_BIT_DEPTHS = {
    0: {1, 2, 4, 8, 16},
    2: {8, 16},
    3: {1, 2, 4, 8},
    4: {8, 16},
    6: {8, 16},
}
COLOR_TYPE_NAMES = {
    0: "灰度",
    2: "RGB",
    3: "调色板",
    4: "灰度+Alpha",
    6: "RGBA",
}


class PngError(Exception):
    """PNG 结构或恢复过程中出现的问题。"""


@dataclass(frozen=True)
class Chunk:
    index: int
    offset: int
    chunk_type: bytes
    data: bytes
    crc: int
    calculated_crc: int

    @property
    def crc_ok(self) -> bool:
        return self.crc == self.calculated_crc


@dataclass(frozen=True)
class GeometryCandidate:
    width: int
    height: int
    row_bytes: int
    stride: int
    same_width: bool
    same_height: bool
    priority: int
    visual_score: float | None = None


@dataclass
class PngAnalysis:
    path: Path
    file_data: bytes
    chunks: list[Chunk]
    width: int
    height: int
    bit_depth: int
    color_type: int
    compression: int
    filter_method: int
    interlace: int
    channels: int
    row_bytes: int
    stride: int
    expected_raw_length: int
    raw: bytes
    decompression_warnings: list[str]
    trailing_length: int
    candidates: list[GeometryCandidate]

    @property
    def ihdr_chunk(self) -> Chunk:
        return self.chunks[0]

    @property
    def actual_full_rows(self) -> int:
        return len(self.raw) // self.stride

    @property
    def row_remainder(self) -> int:
        return len(self.raw) % self.stride

    @property
    def declared_stream_matches(self) -> bool:
        return (
            len(self.raw) == self.expected_raw_length
            and filters_are_valid(self.raw, self.stride, self.height)
        )


def error(message: str) -> None:
    print(f"[-] {message}", file=sys.stderr)


def warning(message: str) -> None:
    print(f"[!] {message}")


def success(message: str) -> None:
    print(f"[+] {message}")


def parse_chunks(file_data: bytes) -> tuple[list[Chunk], int]:
    if not file_data.startswith(PNG_SIGNATURE):
        raise PngError("文件没有合法的 PNG 签名")

    chunks: list[Chunk] = []
    position = len(PNG_SIGNATURE)
    saw_iend = False

    while position < len(file_data):
        if len(file_data) - position < 12:
            raise PngError(
                f"偏移 0x{position:X} 处剩余数据不足一个完整分块"
            )

        length = struct.unpack(">I", file_data[position:position + 4])[0]
        chunk_type = file_data[position + 4:position + 8]
        end = position + 12 + length
        if end > len(file_data):
            raise PngError(
                f"偏移 0x{position:X} 的分块声明长度超过文件末尾"
            )

        chunk_data = file_data[position + 8:position + 8 + length]
        stored_crc = struct.unpack(
            ">I", file_data[position + 8 + length:end]
        )[0]
        calculated_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF

        chunks.append(
            Chunk(
                index=len(chunks),
                offset=position,
                chunk_type=chunk_type,
                data=chunk_data,
                crc=stored_crc,
                calculated_crc=calculated_crc,
            )
        )

        position = end
        if chunk_type == b"IEND":
            saw_iend = True
            break

    if not chunks or chunks[0].chunk_type != b"IHDR":
        raise PngError("第一个 PNG 分块不是 IHDR")
    if len(chunks[0].data) != 13:
        raise PngError("IHDR 分块长度不是 13 字节")
    if not saw_iend:
        raise PngError("未找到 IEND 分块")

    trailing_length = len(file_data) - position
    return chunks, trailing_length


def decompress_limited(compressed: bytes, limit: int) -> tuple[bytes, list[str]]:
    """解压 IDAT，并设置输出上限，避免异常文件造成过量内存占用。"""
    warnings: list[str] = []
    decompressor = zlib.decompressobj()
    pending = compressed
    output = bytearray()

    try:
        while pending:
            allowance = limit + 1 - len(output)
            if allowance <= 0:
                raise PngError(
                    f"IDAT 解压结果超过安全上限 {limit} 字节，"
                    "可通过 --max-raw-mib 调高"
                )

            piece = decompressor.decompress(pending, allowance)
            output.extend(piece)
            if len(output) > limit:
                raise PngError(
                    f"IDAT 解压结果超过安全上限 {limit} 字节，"
                    "可通过 --max-raw-mib 调高"
                )

            if decompressor.unconsumed_tail:
                pending = decompressor.unconsumed_tail
            else:
                pending = b""

        tail = decompressor.flush()
        if len(output) + len(tail) > limit:
            raise PngError(
                f"IDAT 解压结果超过安全上限 {limit} 字节，"
                "可通过 --max-raw-mib 调高"
            )
        output.extend(tail)
    except zlib.error as exc:
        raise PngError(f"IDAT zlib 解压失败：{exc}") from exc

    if not decompressor.eof:
        warnings.append("zlib 压缩流没有正常结束，文件可能被截断")
    if decompressor.unused_data:
        warnings.append(
            f"zlib 流结束后仍有 {len(decompressor.unused_data)} 字节 IDAT 数据"
        )

    return bytes(output), warnings


def row_bytes_for(width: int, channels: int, bit_depth: int) -> int:
    return (width * channels * bit_depth + 7) // 8


def widths_for_row_bytes(
    target_row_bytes: int, channels: int, bit_depth: int
) -> list[int]:
    """求所有满足 ceil(width * bpp / 8) == target_row_bytes 的宽度。"""
    if target_row_bytes <= 0:
        return []

    bits_per_pixel = channels * bit_depth
    lower = ((target_row_bytes - 1) * 8) // bits_per_pixel + 1
    upper = (target_row_bytes * 8) // bits_per_pixel
    widths = []

    for width in range(lower, upper + 1):
        if width <= 0:
            continue
        if row_bytes_for(width, channels, bit_depth) == target_row_bytes:
            widths.append(width)

    return widths


def divisors(number: int):
    """按从小到大枚举正因数，不使用外部依赖。"""
    root = math.isqrt(number)
    for divisor in range(1, root + 1):
        if number % divisor == 0:
            yield divisor
            paired = number // divisor
            if paired != divisor:
                yield paired


def filters_are_valid(raw: bytes, stride: int, rows: int) -> bool:
    if stride <= 1 or rows <= 0 or len(raw) != stride * rows:
        return False

    return all(raw[row * stride] <= 4 for row in range(rows))


def unfilter_row(
    filtered: bytes,
    filter_type: int,
    previous: bytearray,
    bytes_per_pixel: int,
) -> bytearray:
    """按 PNG 规范还原一行像素，供候选质量评分使用。"""
    row = bytearray(filtered)
    size = len(row)

    if filter_type == 0:
        return row

    if filter_type == 1:
        for index in range(bytes_per_pixel, size):
            row[index] = (
                row[index] + row[index - bytes_per_pixel]
            ) & 0xFF
        return row

    if filter_type == 2:
        for index in range(size):
            row[index] = (row[index] + previous[index]) & 0xFF
        return row

    if filter_type == 3:
        for index in range(size):
            left = row[index - bytes_per_pixel] if index >= bytes_per_pixel else 0
            row[index] = (row[index] + ((left + previous[index]) >> 1)) & 0xFF
        return row

    if filter_type == 4:
        for index in range(size):
            left = row[index - bytes_per_pixel] if index >= bytes_per_pixel else 0
            upper = previous[index]
            upper_left = (
                previous[index - bytes_per_pixel]
                if index >= bytes_per_pixel
                else 0
            )
            predictor = left + upper - upper_left
            distance_left = abs(predictor - left)
            distance_upper = abs(predictor - upper)
            distance_upper_left = abs(predictor - upper_left)

            if distance_left <= distance_upper and distance_left <= distance_upper_left:
                png_predictor = left
            elif distance_upper <= distance_upper_left:
                png_predictor = upper
            else:
                png_predictor = upper_left

            row[index] = (row[index] + png_predictor) & 0xFF
        return row

    raise PngError(f"无效的 PNG 行滤波类型：{filter_type}")


def candidate_visual_score(
    raw: bytes,
    candidate: GeometryCandidate,
    channels: int,
    bit_depth: int,
) -> float:
    """
    还原候选图像并计算相邻像素/相邻行的平均绝对差。

    正确几何通常得到明显更低的分数；错误宽高会产生错位行和随机纹理。
    """
    bytes_per_pixel = max(1, (channels * bit_depth + 7) // 8)
    previous = bytearray(candidate.row_bytes)
    difference_sum = 0
    difference_count = 0

    for row_index in range(candidate.height):
        offset = row_index * candidate.stride
        filter_type = raw[offset]
        filtered = raw[offset + 1:offset + candidate.stride]
        current = unfilter_row(
            filtered, filter_type, previous, bytes_per_pixel
        )

        for index in range(bytes_per_pixel, candidate.row_bytes):
            difference_sum += abs(
                current[index] - current[index - bytes_per_pixel]
            )
            difference_count += 1

        for index in range(candidate.row_bytes):
            difference_sum += abs(current[index] - previous[index])
            difference_count += 1

        previous = current

    if difference_count == 0:
        return float("inf")
    return difference_sum / difference_count


def score_candidates(
    candidates: list[GeometryCandidate],
    raw: bytes,
    channels: int,
    bit_depth: int,
) -> list[GeometryCandidate]:
    scored = []
    for candidate in candidates:
        score = candidate_visual_score(
            raw,
            candidate,
            channels,
            bit_depth,
        )
        scored.append(
            GeometryCandidate(
                width=candidate.width,
                height=candidate.height,
                row_bytes=candidate.row_bytes,
                stride=candidate.stride,
                same_width=candidate.same_width,
                same_height=candidate.same_height,
                priority=candidate.priority,
                visual_score=score,
            )
        )
    return scored


def prepare_ambiguous_candidates(
    analysis: PngAnalysis,
    score_limit: int = 32,
) -> None:
    """
    当没有“仅宽度改变”或“仅高度改变”的候选时，对靠前候选做视觉评分。
    正确尺寸通常会在还原后形成连续图像，错误尺寸则会产生随机错位。
    """
    candidates = excluded_current(analysis.candidates)
    if not candidates:
        return
    if any(candidate.priority in (0, 1) for candidate in candidates):
        return

    sample = candidates[:score_limit]
    scored = score_candidates(
        sample,
        analysis.raw,
        analysis.channels,
        analysis.bit_depth,
    )
    scored.sort(
        key=lambda candidate: (
            candidate.visual_score
            if candidate.visual_score is not None
            else float("inf"),
            candidate.width,
            candidate.height,
        )
    )
    analysis.candidates = scored + candidates[score_limit:]


def find_candidates(
    raw_length: int,
    declared_width: int,
    declared_height: int,
    channels: int,
    bit_depth: int,
    interlace: int,
    raw: bytes,
) -> list[GeometryCandidate]:
    if interlace != 0 or raw_length == 0:
        return []

    found: dict[tuple[int, int], GeometryCandidate] = {}

    for rows in sorted(divisors(raw_length)):
        if rows <= 0:
            continue
        stride = raw_length // rows
        if stride <= 1:
            continue

        for width in widths_for_row_bytes(stride - 1, channels, bit_depth):
            if width <= 0 or not filters_are_valid(raw, stride, rows):
                continue

            same_width = width == declared_width
            same_height = rows == declared_height
            if same_width and not same_height:
                priority = 0  # 最常见：仅高度被改
            elif same_height and not same_width:
                priority = 1  # 仅宽度被改
            elif not same_width and not same_height:
                priority = 2  # 宽高同时被改，置信度较低
            else:
                priority = -1  # 当前声明尺寸

            found[(width, rows)] = GeometryCandidate(
                width=width,
                height=rows,
                row_bytes=stride - 1,
                stride=stride,
                same_width=same_width,
                same_height=same_height,
                priority=priority,
            )

    return sorted(
        found.values(),
        key=lambda candidate: (
            candidate.priority,
            abs(candidate.width - declared_width),
            abs(candidate.height - declared_height),
            candidate.width,
            candidate.height,
        ),
    )


def analyze_png(path: Path, max_raw_bytes: int) -> PngAnalysis:
    file_data = path.read_bytes()
    chunks, trailing_length = parse_chunks(file_data)
    ihdr = chunks[0].data

    (
        width,
        height,
        bit_depth,
        color_type,
        compression,
        filter_method,
        interlace,
    ) = struct.unpack(">IIBBBBB", ihdr)

    if width == 0 or height == 0:
        raise PngError("IHDR 中存在 0 宽或 0 高")
    if color_type not in CHANNELS:
        raise PngError(f"不支持的颜色类型 {color_type}")
    if bit_depth not in VALID_BIT_DEPTHS[color_type]:
        raise PngError(
            f"颜色类型 {color_type} 不支持位深 {bit_depth}"
        )
    if compression != 0:
        raise PngError(f"不支持压缩方法 {compression}")
    if filter_method != 0:
        raise PngError(f"不支持滤波方法 {filter_method}")
    if interlace not in (0, 1):
        raise PngError(f"不支持隔行方式 {interlace}")

    idat = b"".join(
        chunk.data for chunk in chunks if chunk.chunk_type == b"IDAT"
    )
    if not idat:
        raise PngError("文件中没有 IDAT 分块")

    raw, decompression_warnings = decompress_limited(idat, max_raw_bytes)
    channels = CHANNELS[color_type]
    row_bytes = row_bytes_for(width, channels, bit_depth)
    stride = 1 + row_bytes
    expected_raw_length = height * stride

    declared_length_matches = (
        len(raw) == expected_raw_length
        and filters_are_valid(raw, stride, height)
    )
    candidates = []
    if not declared_length_matches:
        candidates = find_candidates(
            raw_length=len(raw),
            declared_width=width,
            declared_height=height,
            channels=channels,
            bit_depth=bit_depth,
            interlace=interlace,
            raw=raw,
        )

    return PngAnalysis(
        path=path,
        file_data=file_data,
        chunks=chunks,
        width=width,
        height=height,
        bit_depth=bit_depth,
        color_type=color_type,
        compression=compression,
        filter_method=filter_method,
        interlace=interlace,
        channels=channels,
        row_bytes=row_bytes,
        stride=stride,
        expected_raw_length=expected_raw_length,
        raw=raw,
        decompression_warnings=decompression_warnings,
        trailing_length=trailing_length,
        candidates=candidates,
    )


def print_analysis(analysis: PngAnalysis) -> None:
    print(f"[*] 文件：{analysis.path}")
    print(
        f"[*] IHDR：{analysis.width} x {analysis.height}，"
        f"{analysis.bit_depth}-bit "
        f"{COLOR_TYPE_NAMES[analysis.color_type]}，"
        f"{'Adam7 隔行' if analysis.interlace else '非隔行'}"
    )

    bad_crc_chunks = [
        chunk for chunk in analysis.chunks if not chunk.crc_ok
    ]
    if bad_crc_chunks:
        warning("以下分块 CRC 不正确：")
        for chunk in bad_crc_chunks:
            print(
                f"    0x{chunk.offset:08X} "
                f"{chunk.chunk_type.decode('latin1')}"
            )
    else:
        success("所有 PNG 分块 CRC 均正确")

    if analysis.trailing_length:
        warning(f"IEND 后仍有 {analysis.trailing_length} 字节附加数据")

    print(
        f"[*] 单行扫描长度：1 + {analysis.row_bytes} = "
        f"{analysis.stride} 字节"
    )
    print(f"[*] 按 IHDR 应有像素流：{analysis.expected_raw_length} 字节")
    print(f"[*] IDAT 实际解压为：{len(analysis.raw)} 字节")

    if analysis.decompression_warnings:
        for item in analysis.decompression_warnings:
            warning(item)


def print_alignment(analysis: PngAnalysis) -> None:
    difference = len(analysis.raw) - analysis.expected_raw_length

    if difference == 0 and analysis.row_remainder == 0:
        success("IDAT 解压长度与 IHDR 声明尺寸完全一致")
        return

    warning(
        f"IDAT 与声明尺寸相差 {difference:+d} 字节"
    )

    if analysis.row_remainder == 0:
        warning(
            f"按当前宽度可解释为 {analysis.actual_full_rows} 个完整扫描行，"
            f"比声明高度多/少 "
            f"{analysis.actual_full_rows - analysis.height:+d} 行"
        )
    else:
        warning(
            f"剩余 {analysis.row_remainder} 字节，"
            "无法按当前宽度整除为完整扫描行"
        )


def print_candidates(analysis: PngAnalysis, limit: int = 12) -> None:
    if not analysis.candidates:
        if analysis.declared_stream_matches:
            success("声明尺寸已经能够完整解释 IDAT 扫描流")
        else:
            warning("没有找到可解释整个 IDAT 流的候选宽高")
        return

    if analysis.declared_stream_matches:
        success("声明尺寸已经能够完整解释 IDAT 扫描流")
        return

    print("[*] 几何候选（已检查每一行的滤波类型）：")
    for index, candidate in enumerate(analysis.candidates[:limit], 1):
        changed = []
        if not candidate.same_width:
            changed.append("宽度改变")
        if not candidate.same_height:
            changed.append("高度改变")
        label = "、".join(changed) if changed else "当前声明尺寸"
        print(
            f"    {index:>2}. "
            f"{candidate.width} x {candidate.height}  "
            f"行跨度 {candidate.stride}  "
            f"({label})"
            + (
                f"  连续性评分 {candidate.visual_score:.3f}"
                if candidate.visual_score is not None
                else ""
            )
        )

    if len(analysis.candidates) > limit:
        print(f"    ... 还有 {len(analysis.candidates) - limit} 个候选")


def excluded_current(
    candidates: list[GeometryCandidate],
) -> list[GeometryCandidate]:
    return [
        candidate
        for candidate in candidates
        if candidate.priority >= 0
    ]


def choose_candidate(
    analysis: PngAnalysis,
) -> tuple[GeometryCandidate | None, str]:
    if analysis.declared_stream_matches:
        return None, "声明尺寸与 IDAT 扫描流一致"

    candidates = excluded_current(analysis.candidates)
    if not candidates:
        return None, "没有发现与当前声明尺寸不同的合法候选"

    best_priority = candidates[0].priority
    best = [
        candidate
        for candidate in candidates
        if candidate.priority == best_priority
    ]
    if len(best) != 1:
        if any(candidate.visual_score is None for candidate in best):
            best = score_candidates(
                best,
                analysis.raw,
                analysis.channels,
                analysis.bit_depth,
            )
        best.sort(
            key=lambda candidate: (
                candidate.visual_score
                if candidate.visual_score is not None
                else float("inf"),
                candidate.width,
                candidate.height,
            )
        )

        first_score = best[0].visual_score
        second_score = best[1].visual_score
        confident = (
            first_score is not None
            and second_score is not None
            and first_score + 1.0 < second_score
            and first_score <= second_score * 0.80
        )
        if not confident:
            return None, "最高优先级候选不唯一，请先检查候选列表或手动指定宽高"

    candidate = best[0]
    reason = (
        "仅高度字段不一致"
        if candidate.priority == 0
        else "仅宽度字段不一致"
        if candidate.priority == 1
        else "宽高同时不一致，像素连续性评分最优"
    )
    return candidate, reason


def make_patched_png(
    file_data: bytes, chunks: list[Chunk], width: int, height: int
) -> bytes:
    if not (1 <= width <= 0x7FFFFFFF):
        raise PngError("宽度必须在 1 到 2147483647 之间")
    if not (1 <= height <= 0x7FFFFFFF):
        raise PngError("高度必须在 1 到 2147483647 之间")

    ihdr = chunks[0]
    data_start = ihdr.offset + 8
    crc_start = data_start + 13
    output = bytearray(file_data)

    output[data_start:data_start + 4] = struct.pack(">I", width)
    output[data_start + 4:data_start + 8] = struct.pack(">I", height)

    ihdr_data = bytes(output[data_start:data_start + 13])
    new_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    output[crc_start:crc_start + 4] = struct.pack(">I", new_crc)

    return bytes(output)


def unique_output_path(path: Path) -> Path:
    candidate = path.with_name(f"{path.stem}_restored{path.suffix}")
    if not candidate.exists():
        return candidate

    index = 2
    while True:
        candidate = path.with_name(
            f"{path.stem}_restored_{index}{path.suffix}"
        )
        if not candidate.exists():
            return candidate
        index += 1


def write_restored(
    analysis: PngAnalysis,
    width: int,
    height: int,
    output: Path | None,
) -> Path:
    patched = make_patched_png(
        analysis.file_data,
        analysis.chunks,
        width,
        height,
    )

    destination = output or unique_output_path(analysis.path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(patched)

    # 修复后重新解析，确认 IHDR CRC 和结构均可读取。
    verify = analyze_png(
        destination,
        max_raw_bytes=max(len(analysis.raw) + 1024 * 1024, 16 * 1024 * 1024),
    )
    if not all(chunk.crc_ok for chunk in verify.chunks):
        raise PngError("输出文件仍有错误 CRC，恢复未完成")

    return destination


def report_manual_alignment(
    analysis: PngAnalysis, width: int, height: int
) -> bool:
    if analysis.interlace:
        warning("Adam7 隔行图片无法用简单行跨度验证手动宽高")
        return False

    row_bytes = row_bytes_for(width, analysis.channels, analysis.bit_depth)
    stride = 1 + row_bytes
    expected = height * stride
    print(
        f"[*] 指定尺寸将使用：单行 {stride} 字节，"
        f"总共应有 {expected} 字节"
    )
    print(f"[*] IDAT 实际解压：{len(analysis.raw)} 字节")

    if expected != len(analysis.raw):
        warning(
            f"指定宽高与 IDAT 长度不匹配，相差 "
            f"{len(analysis.raw) - expected:+d} 字节"
        )
        return False

    success("指定宽高与 IDAT 扫描行长度完全匹配")
    return True


def command_check(args: argparse.Namespace) -> int:
    path = Path(args.image).expanduser().resolve()
    if not path.is_file():
        error(f"找不到文件：{path}")
        return 2

    try:
        analysis = analyze_png(path, args.max_raw_mib * 1024 * 1024)
    except (OSError, PngError) as exc:
        error(str(exc))
        return 2

    print_analysis(analysis)
    print_alignment(analysis)
    prepare_ambiguous_candidates(analysis)
    print_candidates(analysis)
    return 0


def command_restore(args: argparse.Namespace) -> int:
    path = Path(args.image).expanduser().resolve()
    if not path.is_file():
        error(f"找不到文件：{path}")
        return 2

    try:
        analysis = analyze_png(path, args.max_raw_mib * 1024 * 1024)
    except (OSError, PngError) as exc:
        error(str(exc))
        return 2

    print_analysis(analysis)
    print_alignment(analysis)
    prepare_ambiguous_candidates(analysis)
    print_candidates(analysis)

    candidate, reason = choose_candidate(analysis)
    if candidate is None:
        if (
            len(analysis.raw) == analysis.expected_raw_length
            and analysis.row_remainder == 0
        ):
            success("PNG 声明尺寸与 IDAT 扫描流一致，无需恢复")
            return 0
        error(reason)
        print(
            "[*] 可使用 set 子命令手动指定原始宽高，例如：\n"
            f'    python "{Path(__file__).name}" set '
            f'"{path}" --width 517 --height 1120'
        )
        return 1

    success(
        f"自动选择 {candidate.width} x {candidate.height}（{reason}）"
    )
    output = (
        Path(args.output).expanduser().resolve()
        if args.output
        else None
    )

    try:
        destination = write_restored(
            analysis,
            candidate.width,
            candidate.height,
            output,
        )
    except (OSError, PngError) as exc:
        error(str(exc))
        return 2

    success(f"已输出恢复后的 PNG：{destination}")
    return 0


def command_set(args: argparse.Namespace) -> int:
    path = Path(args.image).expanduser().resolve()
    if not path.is_file():
        error(f"找不到文件：{path}")
        return 2

    try:
        analysis = analyze_png(path, args.max_raw_mib * 1024 * 1024)
    except (OSError, PngError) as exc:
        error(str(exc))
        return 2

    print_analysis(analysis)
    aligned = report_manual_alignment(
        analysis, args.width, args.height
    )
    if not aligned and not args.allow_mismatch:
        error(
            "为避免生成损坏图片，已停止。若确实需要写入，"
            "请追加 --allow-mismatch"
        )
        return 1

    output = (
        Path(args.output).expanduser().resolve()
        if args.output
        else None
    )
    try:
        destination = write_restored(
            analysis,
            args.width,
            args.height,
            output,
        )
    except (OSError, PngError) as exc:
        error(str(exc))
        return 2

    success(f"已写入指定宽高并重算 IHDR CRC：{destination}")
    return 0


def command_batch(args: argparse.Namespace) -> int:
    paths: list[Path] = []
    for item in args.inputs:
        base = Path(item).expanduser().resolve()
        if base.is_dir():
            paths.extend(sorted(base.rglob("*.png")))
            paths.extend(sorted(base.rglob("*.PNG")))
        elif base.is_file():
            paths.append(base)
        else:
            warning(f"跳过不存在的路径：{base}")

    unique_paths = list(dict.fromkeys(path.resolve() for path in paths))
    if not unique_paths:
        error("没有找到 PNG 文件")
        return 2

    restored_count = 0
    skipped_count = 0
    output_dir = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir
        else None
    )

    for path in unique_paths:
        print(f"\n===== {path} =====")
        try:
            analysis = analyze_png(path, args.max_raw_mib * 1024 * 1024)
        except (OSError, PngError) as exc:
            error(str(exc))
            skipped_count += 1
            continue

        print_alignment(analysis)
        candidate, reason = choose_candidate(analysis)
        if candidate is None:
            success("未发现可自动恢复的宽高异常")
            skipped_count += 1
            continue

        destination = None
        if output_dir is not None:
            destination = output_dir / f"{path.stem}_restored.png"
            index = 2
            while destination.exists():
                destination = output_dir / (
                    f"{path.stem}_restored_{index}.png"
                )
                index += 1

        try:
            output = write_restored(
                analysis,
                candidate.width,
                candidate.height,
                destination,
            )
        except (OSError, PngError) as exc:
            error(str(exc))
            skipped_count += 1
            continue

        success(
            f"恢复为 {candidate.width} x {candidate.height}"
            f"（{reason}）：{output}"
        )
        restored_count += 1

    print(
        f"\n[*] 批处理完成：恢复 {restored_count} 个，"
        f"跳过 {skipped_count} 个"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "检测并恢复 IHDR 宽高与 IDAT 扫描流不一致的 PNG；"
            "适用于 CRC 已被重新计算、pngcheck 不会直接报错的篡改。"
        )
    )
    parser.add_argument(
        "--version",
        action="version",
        version="PNG-Dimension-Restorer 1.00",
    )

    subparsers = parser.add_subparsers(dest="command")

    def add_common(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--max-raw-mib",
            type=int,
            default=512,
            help="IDAT 解压结果安全上限，单位 MiB（默认：512）",
        )

    check = subparsers.add_parser(
        "check",
        help="只检查，不改动文件",
    )
    check.add_argument("image", help="待检查的 PNG")
    add_common(check)
    check.set_defaults(func=command_check)

    restore = subparsers.add_parser(
        "restore",
        help="自动检测并输出恢复后的 PNG",
    )
    restore.add_argument("image", help="待恢复的 PNG")
    restore.add_argument(
        "-o",
        "--output",
        help="输出路径；默认在原文件旁生成 *_restored.png",
    )
    add_common(restore)
    restore.set_defaults(func=command_restore)

    set_dims = subparsers.add_parser(
        "set",
        help="手动指定原始宽高并输出 PNG",
    )
    set_dims.add_argument("image", help="待修复的 PNG")
    set_dims.add_argument("--width", type=int, required=True)
    set_dims.add_argument("--height", type=int, required=True)
    set_dims.add_argument(
        "-o",
        "--output",
        help="输出路径；默认在原文件旁生成 *_restored.png",
    )
    set_dims.add_argument(
        "--allow-mismatch",
        action="store_true",
        help="即使指定宽高与 IDAT 行长度不匹配也强制输出",
    )
    add_common(set_dims)
    set_dims.set_defaults(func=command_set)

    batch = subparsers.add_parser(
        "batch",
        help="递归检查文件或目录中的 PNG 并自动恢复",
    )
    batch.add_argument(
        "inputs",
        nargs="+",
        help="PNG 文件或包含 PNG 的目录",
    )
    batch.add_argument(
        "--output-dir",
        help="批量恢复输出目录；省略时输出到各原文件旁",
    )
    add_common(batch)
    batch.set_defaults(func=command_batch)

    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass

    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
