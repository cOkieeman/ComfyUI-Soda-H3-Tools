"""Merge finished H3 segments using the receipts saved with their videos."""
from glob import escape
import json
from pathlib import Path

from .nodes import minimax_directory, project_name, project_prefix
from .studio import merge_clips, output_path, record_path


def stream_settings(path, dimensions):
    import av

    with av.open(str(path)) as media:
        if len(media.streams.video) != 1 or len(media.streams.audio) > 1:
            raise ValueError("分段应包含一个视频流和至多一个音轨")
        video = media.streams.video[0]
        codec = video.codec_context
        if [codec.width, codec.height] != dimensions:
            raise ValueError("视频实际尺寸与完成记录不一致")
        settings = [(video.index, codec.name, codec.width, codec.height, codec.format.name,
                     video.average_rate, video.time_base, codec.extradata)]
        for audio in media.streams.audio:
            codec = audio.codec_context
            settings.append((audio.index, codec.name, codec.sample_rate, codec.layout.name,
                             audio.time_base, codec.extradata))
        # A fast-start MP4 can retain a valid header even after part of its media is lost.
        streams = [video, *media.streams.audio]
        packets = {s.index: 0 for s in streams}
        for packet in media.demux(*streams):
            if packet.is_corrupt:
                raise ValueError("MP4 含有损坏的音视频数据包")
            if packet.size:
                packets[packet.stream.index] += 1
        if any(not packets[s.index] or (s.frames and packets[s.index] < s.frames) for s in streams):
            raise ValueError("MP4 的音视频数据不完整")
        return settings


def selected_records(project, mode, take, start, end):
    if not 1 <= start <= end <= 9999:
        raise ValueError("起止段号须满足 1 ≤ 起始段 ≤ 结束段 ≤ 9999。")
    if mode in ("standard", "upscale"):
        prefix = project_prefix(project, mode)
        legacy_root = f"h3_context/teacher/{project}/{mode}"
    elif mode in ("preview", "final") and 1 <= take <= 9999 and end <= 3:
        prefix = project_prefix(project, mode, take)
        legacy_root = f"h3_context/{mode}/{project}/take_{take:03d}"
    else:
        raise ValueError("请选择有效模式；旧日常控制的 preview/final 只支持第 1–3 段及版本 1–9999。")

    # Match the whole project once. Never fill a gap in a new chain with an old clip.
    pattern = escape(Path(prefix).name) + "_clip_?????.soda.json"
    legacy = output_path(legacy_root).is_dir() and not any(minimax_directory().glob(pattern))
    root = legacy_root if legacy else prefix
    records = []
    previous_chain = []
    seen_videos = set()
    reference_settings = None
    for segment in range(start, end + 1):
        path = (output_path(f"{legacy_root}/clip_{segment:05d}.soda.json") if legacy
                else record_path(prefix, segment))
        try:
            if not path.is_file():
                raise ValueError("没有完成记录")
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or (
                record.get("project"), record.get("root"), record.get("segment")
            ) != (project, root, segment):
                raise ValueError("完成记录中的项目、模式或段号不匹配")
            chain = record.get("signatures")
            signature = record.get("signature")
            if not (isinstance(chain, list) and len(chain) >= segment and
                    all(isinstance(s, str) and s for s in chain[:segment]) and chain[segment - 1] == signature):
                raise ValueError("完成记录缺少有效的分段签名")
            if previous_chain and chain[:segment - 1] != previous_chain:
                raise ValueError("与所选前段不属于同一次续段，请核对重做后的分段")
            # Older Studio IDs were deterministic. A later save of an earlier clip
            # is evidence of a rerender even if those settings hashes still match.
            if (legacy and mode in ("preview", "final") and records and
                    "saved_at" in records[-1] and "saved_at" in record and
                    records[-1]["saved_at"] > record["saved_at"]):
                raise ValueError("前段保存时间晚于本段，请核对重做后的分段")
            previous_chain = chain[:segment]
            video_name = record.get("video")
            if not isinstance(video_name, str) or not video_name:
                raise ValueError("完成记录缺少视频路径")
            video = output_path(video_name)
            if video.suffix.lower() != ".mp4" or not video.is_file():
                raise ValueError(f"找不到分段 MP4：{video_name}")
            if video in seen_videos:
                raise ValueError("多个段号指向同一视频")
            seen_videos.add(video)
            dimensions = record.get("dimensions", [record.get("width"), record.get("height")])
            settings = stream_settings(video, dimensions)
            if reference_settings is not None and settings != reference_settings:
                raise ValueError("视频编码、画幅、帧率、时间基或音轨设置与首个所选分段不一致")
            reference_settings = settings
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"第 {segment} 段：{exc}") from exc
        records.append(record)
    return records


class SodaH3MergeExisting:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "project": ("STRING", {"default": "三段练习"}),
            "mode": (["standard", "upscale", "preview", "final"], {
                "tooltip": "项目与段号用 standard/upscale；旧日常控制用 preview/final。"}),
            "start_segment": ("INT", {"default": 1, "min": 1, "max": 9999}),
            "end_segment": ("INT", {"default": 3, "min": 1, "max": 9999}),
            "take": ("INT", {"default": 1, "min": 1, "max": 9999, "tooltip": "仅旧日常控制使用版本号。"}),
        }}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("合片路径",)
    FUNCTION = "merge"
    OUTPUT_NODE = True
    CATEGORY = "Soda/H3"
    DESCRIPTION = "直接合并已有 MP4，起止段均包含在内。仅写入当前输出根的已有 MiniMax 目录。"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def merge(self, project, mode, start_segment, end_segment, take=1):
        project = project_name(project)
        directory = minimax_directory()
        records = selected_records(project, mode, take, start_segment, end_segment)
        version = f"_v{take:03d}" if mode in ("preview", "final") else ""
        prefix = f"{project}_{mode}{version}_S{start_segment:04d}-S{end_segment:04d}"
        path = merge_clips(records, directory / prefix)
        preview = {"filename": path.name, "subfolder": "MiniMax", "type": "output"}
        return {"ui": {"images": [preview], "animated": (True,), "text": [str(path)]}, "result": (str(path),)}
