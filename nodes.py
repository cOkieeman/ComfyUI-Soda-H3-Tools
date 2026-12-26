from pathlib import Path
import re


_INVALID_PROJECT_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def validate_project_id(project_id):
    value = project_id.strip()
    if not value:
        return "项目名称不能为空。"
    if value in {".", ".."}:
        return "项目名称不能是 . 或 ..。"
    if _INVALID_PROJECT_CHARS.search(value):
        return '项目名称不能包含 < > : " / \\ | ? *。'
    if value.endswith((" ", ".")):
        return "项目名称不能以空格或句点结尾。"
    if len(value) > 80:
        return "项目名称最多 80 个字符。"
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', value, re.I):
        return "项目名称不能使用 Windows 保留名称。"
    return None


def project_name(value):
    error = validate_project_id(value)
    if error:
        raise ValueError(error)
    return value.strip()


def minimax_directory():
    import folder_paths

    directory = Path(folder_paths.get_output_directory()).resolve() / "MiniMax"
    if not directory.is_dir() or directory.resolve() != directory:
        raise ValueError("当前 ComfyUI 输出目录缺少已有的 MiniMax 底模目录，请核对输出根。")
    return directory


def project_prefix(project, mode, take=None):
    """A filename stem relative to output, never a project directory."""
    project = project_name(project)
    if mode not in ("preview", "final", "standard", "upscale"):
        raise ValueError("请选择有效模式。")
    if take is not None and (mode not in ("preview", "final") or
                             type(take) is not int or not 1 <= take <= 9999):
        raise ValueError("请选择有效版本号。")
    version = f"_v{take:03d}" if take is not None else ""
    return f"{minimax_directory().name}/{project}_{mode}{version}"


def clip_filename(prefix, segment, extension="safetensors"):
    return f"{prefix}_clip_{segment:05d}.{extension}"


def latent_paths(prefix, segment):
    # A shared directory alone cannot identify which project's clip to load.
    previous = clip_filename(prefix, segment - 1) if segment > 1 else ""
    return previous, f"{prefix}_clip"


class SodaH3ProjectControl:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "project_id": (
                    "STRING",
                    {
                        "default": "H3_Project",
                        "multiline": False,
                        "tooltip": "同一条分段生成链使用相同的项目名称。",
                    },
                ),
                "segment": (
                    "INT",
                    {
                        "default": 1,
                        "min": 1,
                        "max": 9999,
                        "step": 1,
                        "tooltip": "当前生成段。第 1 段不读取上一段，第 N 段读取 N-1。",
                    },
                ),
                "stage": (
                    ["preview", "final"],
                    {
                        "default": "preview",
                        "tooltip": "预览链和最终链使用不同文件名前缀，避免 latent 混用。",
                    },
                ),
                "continuation_style": (
                    ["motion_only", "motion_plus_reference"],
                    {
                        "default": "motion_only",
                        "tooltip": (
                            "续段默认只使用上一段 Motion Context latent，减少参考图重新解释服装/身体状态。"
                            "需要长期强化人物身份时选择 motion_plus_reference。"
                        ),
                    },
                ),
            }
        }

    RETURN_TYPES = (
        "STRING", "INT", "INT", "STRING", "STRING", "STRING",
        "BOOLEAN", "BOOLEAN", "BOOLEAN",
    )
    RETURN_NAMES = (
        "project_id",
        "segment",
        "previous_segment",
        "video_prefix",
        "latent_load_path",
        "latent_save_prefix",
        "is_continuation",
        "is_final",
        "use_reference_on_continuation",
    )
    FUNCTION = "build"
    CATEGORY = "Soda/H3"
    DESCRIPTION = "集中生成 H3 项目名、段号、视频输出和 Motion Context latent 路径。"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")  # Recheck the output directory on every queue.

    @classmethod
    def VALIDATE_INPUTS(cls, project_id, segment, stage, continuation_style="motion_only"):
        error = validate_project_id(project_id)
        if error:
            return error
        if not 1 <= segment <= 9999:
            return "段号必须在 1 到 9999 之间。"
        if stage not in {"preview", "final"}:
            return "阶段只能是 preview 或 final。"
        if continuation_style not in {"motion_only", "motion_plus_reference"}:
            return "续段策略只能是 motion_only 或 motion_plus_reference。"
        return True

    def build(self, project_id, segment, stage, continuation_style="motion_only"):
        valid = self.VALIDATE_INPUTS(project_id, segment, stage, continuation_style)
        if valid is not True:
            raise ValueError(valid)
        project_id = project_id.strip()
        previous_segment = segment - 1
        prefix = project_prefix(project_id, stage)
        return (
            project_id,
            segment,
            previous_segment,
            f"{prefix}_{segment:04d}",
            *latent_paths(prefix, segment),
            segment > 1,
            stage == "final",
            continuation_style == "motion_plus_reference",
        )


NODE_CLASS_MAPPINGS = {
    "SodaH3ProjectControl": SodaH3ProjectControl,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "SodaH3ProjectControl": "Soda H3 项目控制",
}
