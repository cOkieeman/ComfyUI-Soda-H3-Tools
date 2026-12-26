"""Daily H3 controls. Sampling remains in the native ComfyUI graph."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid

import folder_paths

from .nodes import clip_filename, latent_paths, minimax_directory, project_name, project_prefix


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def output_path(relative):
    root = Path(folder_paths.get_output_directory()).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("输出路径必须在 ComfyUI/output 内。")
    return path


def record_path(prefix, segment):
    return output_path(clip_filename(prefix, segment, "soda.json"))


def previous_records(prefix, segment):
    """Check the entire saved chain, including the actual render behind each clip."""
    # Each receipt contains its full ancestry. Stream them to keep memory linear.
    signatures = []
    for i in range(1, segment):
        path = record_path(prefix, i)
        if not path.is_file():
            raise ValueError(f"第 {i} 段尚未完整保存。请先用同一项目、版本和模式生成第 {i} 段。")
        prior = json.loads(path.read_text(encoding="utf-8"))
        signature = prior.get("signature")
        if (prior.get("root") != prefix or prior.get("segment") != i or
                not isinstance(signature, str) or not signature or
                prior.get("signatures") != [*signatures, signature]):
            raise ValueError(f"前段已重做或记录不匹配，第 {i} 段仍接着旧结果；请从第 {i} 段重跑。")
        latent = output_path(clip_filename(prefix, i))
        if not latent.is_file() or not output_path(prior["video"]).is_file():
            raise ValueError(f"第 {i} 段的视频或 latent 已被移动/删除，请重新生成。")
        stat = latent.stat()
        if prior.get("latent_stat") != [stat.st_size, stat.st_mtime_ns]:
            raise ValueError(f"第 {i} 段保存中断或 latent 已被覆盖，请先重新运行第 {i} 段。")
        signatures.append(signature)
        yield prior


def new_receipt(project, stage, segment, prefix, signatures):
    # Only completed predecessors have IDs. The saver appends its own after encoding.
    return dict(schema=2, project=project, stage=stage, segment=segment, root=prefix,
                signatures=signatures)


def check_save_chain(data):
    """Reject a stale queued render and retain just the inputs needed for auto-merge."""
    segment = data["segment"]
    if len(data["signatures"]) != segment - 1:
        raise ValueError("保存信息中的前段数量不正确。")
    merge_inputs = []
    for index, prior in enumerate(previous_records(data["root"], segment)):
        if prior["signature"] != data["signatures"][index]:
            raise ValueError("前段已重做，本段仍接着旧结果，请重新运行本段。")
        if segment == 3:
            merge_inputs.append(prior)
    return merge_inputs


def frame_count(seconds):
    frames = max(5, round(float(seconds) * 24))
    return frames + (5 - frames % 17) % 17


def canvas(image, megapixels):
    h, w = image.shape[1:3]
    factor = min(math.sqrt(float(megapixels) * 1_000_000 / (w * h)), 1344 / max(w, h), 768 / min(w, h))
    return max(32, int(w * factor) // 32 * 32), max(32, int(h * factor) // 32 * 32)


class SodaH3ShotPlan:
    @classmethod
    def INPUT_TYPES(cls):
        required = {"common": ("STRING", {"default": "", "multiline": True, "tooltip": "每段共用的场景、主体与风格描述。策划说明不要填在这里。"})}
        for i in range(1, 4):
            required[f"shot_{i}"] = ("STRING", {"default": "", "multiline": True, "tooltip": f"第 {i} 段实际发送给 H3 的提示词。"})
            required[f"seconds_{i}"] = ("FLOAT", {"default": 5.0, "min": 1.0, "max": 10.0, "step": 0.5, "tooltip": "目标时长；会向上对齐 H3 的 17k+5 帧规则。续段还会扣除重叠帧。"})
        return {"required": required}

    RETURN_TYPES = ("SODA_H3_PLAN",)
    RETURN_NAMES = ("三段计划",)
    FUNCTION = "build"
    CATEGORY = "Soda/H3"

    def build(self, common, **kwargs):
        return ({"common": common.strip(), "shots": [{"prompt": kwargs[f"shot_{i}"].strip(), "seconds": kwargs[f"seconds_{i}"]} for i in range(1, 4)]},)


class SodaH3Studio:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "plan": ("SODA_H3_PLAN",), "image": ("IMAGE",),
            "project": ("STRING", {"default": "我的第一条短片"}),
            "take": ("INT", {"default": 1, "min": 1, "max": 9999, "tooltip": "新一轮尝试增加版本号，旧视频保留。更换模型或 LoRA 时必须增加版本号。"}),
            "segment": ("INT", {"default": 1, "min": 1, "max": 3, "tooltip": "先运行第1段，检查满意后改为2，再改为3。"}),
            "stage": (["preview", "final"], {"default": "preview", "tooltip": "preview=4步；final=20步。换档必须从第1段重新跑。"}),
            "megapixels": (["0.4", "0.6", "0.8"], {"default": "0.4", "tooltip": "跟随输入图比例，宽高对齐32。同一条续段链不要中途改。"}),
            "seed": ("INT", {"default": 20261001, "min": 0, "max": 0xffffffffffffffff, "control_after_generate": False, "tooltip": "固定起始种子；每段自动加1。重新尝试建议增加版本号后改种子。"}),
            "attention": (["standard", "sparse_test"], {"default": "standard", "tooltip": "默认稳定路径。sparse_test 为待实测的原生稀疏路径，切换后从第1段重跑。"}),
        }}

    RETURN_TYPES = ("STRING", "INT", "INT", "STRING", "STRING", "STRING", "BOOLEAN", "BOOLEAN", "BOOLEAN", "STRING", "INT", "INT", "INT", "INT", "BOOLEAN", "STRING", "STRING")
    RETURN_NAMES = ("project", "segment", "previous_segment", "video_prefix", "latent_load_path", "latent_save_prefix", "is_continuation", "is_final", "use_reference", "prompt", "frames", "width", "height", "seed", "sparse", "receipt", "status")
    FUNCTION = "build"
    CATEGORY = "Soda/H3"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # Recheck files and predecessor receipts on every queue, even after deletion/re-render.
        return float("nan")

    def build(self, plan, image, project, take, segment, stage, megapixels, seed, attention):
        project = project_name(project)
        if segment not in (1, 2, 3) or stage not in ("preview", "final") or take is None:
            raise ValueError("请选择有效段号和档位。")
        prefix = project_prefix(project, stage, take)
        width, height = canvas(image, megapixels)
        image_hash = hashlib.sha256(image.detach().cpu().contiguous().numpy().tobytes()).hexdigest()
        base = {"project": project, "take": take, "stage": stage, "width": width, "height": height, "seed": seed, "attention": attention, "image": image_hash, "common": plan["common"]}
        signatures = []
        for i, prior in enumerate(previous_records(prefix, segment), 1):
            if prior.get("config_signature") != digest({**base, "shots": plan["shots"][:i]}):
                raise ValueError(f"第 {i} 段与当前设置不一致。输入图、前段提示词、时长、种子、尺寸或加速模式已变化；请从受影响的前段重新生成，或增加版本号从第1段开始。")
            signatures.append(prior["signature"])
        shot = plan["shots"][segment - 1]
        if not shot["prompt"]:
            raise ValueError(f"请先填写第 {segment} 段提示词。")
        prompt = "\n\n".join(part for part in (plan["common"], shot["prompt"]) if part)
        frames = frame_count(shot["seconds"])
        receipt = new_receipt(project, stage, segment, prefix, signatures)
        receipt.update(base, config_signature=digest({**base, "shots": plan["shots"][:segment]}),
                       prompt=prompt, frames=frames, segment_seed=(seed + segment - 1) % (2**64))
        status = f"{project} / v{take} / {stage} / 第{segment}段 · {width}×{height} · {frames}帧（续段另扣重叠）"
        print(f"[Soda H3] {status}")
        return (project, segment, segment-1, f"{prefix}_{segment:04d}", *latent_paths(prefix, segment),
                segment > 1, stage == "final", False, prompt, frames, width, height, receipt["segment_seed"],
                attention == "sparse_test", json.dumps(receipt, ensure_ascii=False), status)


def publish_merge(temporary, prefix):
    """Publish a complete MP4 without replacing a previous or concurrent export."""
    pattern = re.compile(re.escape(prefix.name) + r"_(\d+)\.mp4$", re.IGNORECASE)
    numbers = (int(m[1]) for path in prefix.parent.iterdir() if (m := pattern.fullmatch(path.name)))
    counter = max(numbers, default=0) + 1
    while True:
        target = prefix.with_name(f"{prefix.name}_{counter:05d}.mp4")
        try:
            if os.name == "nt":
                os.rename(temporary, target)  # Windows rename fails if the destination exists.
            else:
                os.link(temporary, target)
            return target
        except FileExistsError:
            counter += 1


def merge_clips(records, prefix):
    import imageio_ffmpeg

    def quote(path):
        return str(path).replace("\\", "/").replace("'", "'\\''")

    with tempfile.TemporaryDirectory(prefix="soda-h3-concat-") as directory:
        listing = Path(directory) / "clips.txt"
        listing.write_text("\n".join(f"file '{quote(output_path(r['video']))}'" for r in records), encoding="utf-8")
        with tempfile.NamedTemporaryFile(dir=prefix.parent, prefix=".soda-h3-", suffix=".tmp.mp4", delete=False) as file:
            temporary = Path(file.name)
        try:
            command = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                       "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0:v:0",
                       "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(temporary)]
            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                    timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode:
                raise RuntimeError("分段合并失败：" + result.stderr[-1200:])
            return publish_merge(temporary, prefix)
        finally:
            temporary.unlink(missing_ok=True)


class SodaH3Save:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video": ("VIDEO",), "latent_path": ("STRING", {"forceInput": True}), "receipt": ("STRING", {"forceInput": True})}, "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"}}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("保存位置",)
    FUNCTION = "save"
    CATEGORY = "Soda/H3"
    OUTPUT_NODE = True

    def save(self, video, latent_path, receipt, prompt=None, extra_pnginfo=None):
        from comfy_api.latest import Types
        data = json.loads(receipt)
        # Old queued receipts contain directory names. Never pass them to ComfyUI,
        # which creates missing directories while allocating a filename.
        if data.get("schema") != 2:
            raise ValueError("保存信息已过期，请从第 1 段重新运行控制节点。")
        segment = data["segment"]
        is_studio = data["stage"] in ("preview", "final")
        if (not 1 <= segment <= (3 if is_studio else 9999)
                or is_studio != (data.get("take") is not None)):
            raise ValueError("保存信息中的段号或版本不正确。")
        prefix = project_prefix(data["project"], data["stage"], data.get("take"))
        if data["root"] != prefix:
            raise ValueError("保存信息中的文件前缀不匹配，请重新运行控制节点。")
        expected = output_path(clip_filename(prefix, segment))
        if Path(latent_path).resolve() != expected or not expected.is_file():
            raise ValueError("latent 保存路径与本段不一致，已停止保存完成记录。")
        check_save_chain(data)
        w, h = video.get_dimensions()
        directory, filename, counter, _, _ = folder_paths.get_save_image_path(
            f"{prefix}_{segment:04d}", folder_paths.get_output_directory(), w, h)
        destination = minimax_directory()
        if Path(directory).resolve() != destination or Path(filename).name != filename:
            raise ValueError("视频只能平铺到已有的 MiniMax 底模目录。")
        name = f"{filename}_{counter:05d}_.mp4"
        path = destination / name
        metadata = dict(extra_pnginfo or {})
        if prompt is not None:
            metadata["prompt"] = prompt
        video.save_to(str(path), format=Types.VideoContainer("mp4"), codec=Types.VideoCodec("h264"), metadata=metadata)
        # A prepared receipt may be reused, or a predecessor replaced during encoding.
        previous = check_save_chain(data)
        data["signature"] = uuid.uuid4().hex
        data["signatures"].append(data["signature"])
        stat = expected.stat()
        data.update(video=f"{destination.name}/{name}", latent_stat=[stat.st_size, stat.st_mtime_ns], saved_at=time.time())
        record = record_path(prefix, segment)
        temporary = record.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, record)
        previews = [{"filename": name, "subfolder": destination.name, "type": "output"}]
        message = f"第{segment}段已保存：{path}"
        if segment == 3:
            full = merge_clips([*previous, data], output_path(f"{prefix}_完整三段"))
            previews.append({"filename": full.name, "subfolder": destination.name, "type": "output"})
            message += f"\n完整三段：{full}"
        print(f"[Soda H3] {message}")
        return {"ui": {"images": previews, "animated": (True,), "text": [message]}, "result": (message,)}


NODE_CLASS_MAPPINGS = {"SodaH3ShotPlan": SodaH3ShotPlan, "SodaH3Studio": SodaH3Studio, "SodaH3Save": SodaH3Save}
NODE_DISPLAY_NAME_MAPPINGS = {"SodaH3ShotPlan": "Soda H3 · 三段分镜", "SodaH3Studio": "Soda H3 · 日常控制", "SodaH3Save": "Soda H3 · 保存与三段合并"}
