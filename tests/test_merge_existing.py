import concurrent.futures
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import av
import imageio_ffmpeg

from test_sequence import folder, studio

remerge = importlib.import_module("soda_sequence_test.remerge")


def frames_and_audio(path):
    with av.open(str(path)) as media:
        frames = [bytes(frame.reformat(format="gray").planes[0])[0] for frame in media.decode(video=0)]
    with av.open(str(path)) as media:
        samples = sum(frame.samples for frame in media.decode(audio=0))
    return frames, samples


class MergeExistingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures = tempfile.TemporaryDirectory()
        cls.addClassCleanup(fixtures.cleanup)
        cls.media = []
        for index in range(6):
            target = Path(fixtures.name) / f"clip{index}.mp4"
            channel = 32 + 30 * index
            color = f"0x{channel:02x}{channel:02x}{channel:02x}"
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi",
                            "-i", f"color={color}:s=64x64:r=24:d=0.25", "-f", "lavfi",
                            "-i", f"sine=frequency={400 + 40 * index}:duration=0.25:sample_rate=48000",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(target)], check=True)
            cls.media.append(target)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.destination = self.output / "MiniMax"
        self.destination.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(folder, "get_output_directory", return_value=temp.name, create=True).start()
        self.project = "小鸟's 短片"
        self.node = remerge.SodaH3MergeExisting()

    def make_chain(self, mode="standard", count=6, *, flat=False):
        teacher = mode in ("upscale", "standard")
        if flat:
            version = "" if teacher else "_v002"
            root = f"MiniMax/{self.project}_{mode}{version}"
        else:
            root = (f"h3_context/teacher/{self.project}/{mode}" if teacher
                    else f"h3_context/{mode}/{self.project}/take_002")
            (self.output / root).mkdir(parents=True, exist_ok=True)
        paths = []
        for seq in range(1, count + 1):
            if flat:
                source = self.output / f"{root}_{seq:04d}_00001_.mp4"
                path = self.output / f"{root}_clip_{seq:05d}.soda.json"
            else:
                source = (self.output / "MiniMax_H3" / f"{self.project}_{mode}_{seq}.mp4" if seq % 2 else
                          self.output / "MiniMax_H3" / mode / self.project / f"{seq}.mp4")
                source.parent.mkdir(parents=True, exist_ok=True)
                path = self.output / root / f"clip_{seq:05d}.soda.json"
            shutil.copyfile(self.media[seq - 1], source)
            signatures = [f"sig-{i}" for i in range(1, (seq if flat or teacher else 3) + 1)]
            record = dict(project=self.project, segment=seq, root=root, signature=signatures[seq - 1],
                          signatures=signatures, video=source.relative_to(self.output).as_posix())
            record.update({"dimensions": [64, 64]} if teacher else {"width": 64, "height": 64})
            path.write_text(json.dumps(record), encoding="utf-8")
            paths.append(path)
        return paths

    def merge(self, mode, first, last):
        result = self.node.merge(self.project, mode, first, last, take=2)
        path = Path(result["result"][0])
        self.assertEqual(path.parent, self.destination)
        self.assertEqual(result["ui"]["images"][0]["filename"], path.name)
        self.assertEqual(result["ui"]["images"][0]["subfolder"], "MiniMax")
        return path

    def test_flat_records_merge_in_order_with_audio_in_all_modes(self):
        expected = [value for clip in self.media[:3] for value in frames_and_audio(clip)[0]]
        for mode in ("standard", "upscale", "preview", "final"):
            with self.subTest(mode=mode):
                self.make_chain(mode, 3, flat=True)
                frames, samples = frames_and_audio(self.merge(mode, 1, 3))
                self.assertEqual(frames, expected)
                self.assertGreaterEqual(samples, 3 * 0.25 * 48000)
                self.assertEqual(list(self.output.iterdir()), [self.destination])
                self.assertTrue(all(path.is_file() for path in self.destination.iterdir()))

    def test_new_first_segment_blocks_legacy_fallback_even_for_later_range(self):
        for mode in ("standard", "preview"):
            with self.subTest(mode=mode):
                self.make_chain(mode, 3)
                self.make_chain(mode, 1, flat=True)
                before = set(self.destination.iterdir())
                for start in (1, 2):
                    with self.assertRaisesRegex(ValueError, "第 2 段.*没有完成记录"):
                        self.merge(mode, start, 3)
                self.assertEqual(set(self.destination.iterdir()), before)

    def test_studio_rerender_with_same_settings_cannot_merge_stale_second(self):
        first, _, _ = self.make_chain("preview", 3, flat=True)
        record = json.loads(first.read_bytes())
        record.update(signature="rerender-1", signatures=["rerender-1"])
        first.write_text(json.dumps(record), encoding="utf-8")
        before = set(self.destination.iterdir())
        with self.assertRaisesRegex(ValueError, "第 2 段.*同一次"):
            self.merge("preview", 1, 3)
        self.assertEqual(set(self.destination.iterdir()), before)

    def test_legacy_studio_rejects_reversed_save_times_with_unchanged_hashes(self):
        paths = self.make_chain("preview", 2)
        for path, saved_at in zip(paths, (200.0, 100.0)):
            data = json.loads(path.read_bytes())
            data["saved_at"] = saved_at
            path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "第 2 段.*保存时间"):
            self.merge("preview", 1, 2)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_teacher_range_and_no_latents(self):
        records = self.make_chain()
        full = self.merge("standard", 1, 6)
        expected = [value for clip in self.media for value in frames_and_audio(clip)[0]]
        frames, samples = frames_and_audio(full)
        self.assertEqual(frames, expected)
        self.assertGreaterEqual(samples, 6 * 0.25 * 48000)
        records[0].unlink()
        records[1].unlink()
        cut = self.merge("standard", 3, 5)
        self.assertEqual(frames_and_audio(cut)[0], expected[12:30])
        second = self.merge("standard", 3, 5)
        self.assertNotEqual(cut, second)
        self.assertEqual(list(self.destination.glob("*.txt")), [])

    def test_legacy_take_and_upscale(self):
        for mode in ("preview", "final", "upscale"):
            with self.subTest(mode=mode):
                self.make_chain(mode, 3)
                result = self.merge(mode, 2, 3)
                self.assertEqual(len(frames_and_audio(result)[0]), 12)

    def test_invalid_range_missing_or_changed_inputs_never_publish(self):
        paths = self.make_chain()
        def change(path, **keys):
            value = json.loads(path.read_bytes())
            path.write_text(json.dumps({**value, **keys}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "起止"):
            self.merge("standard", 6, 2)
        data = json.loads(paths[3].read_bytes())
        chain = data["signatures"].copy()
        chain[2] = "obsolete"
        change(paths[3], signatures=chain)
        with self.assertRaisesRegex(ValueError, "第 4 段.*同一次"):
            self.merge("standard", 3, 5)
        change(paths[3], **data)
        change(paths[3], video=json.loads(paths[2].read_bytes())["video"])
        with self.assertRaisesRegex(ValueError, "同一视频"):
            self.merge("standard", 3, 5)
        change(paths[3], **data)
        change(paths[3], dimensions=[32, 64])
        with self.assertRaisesRegex(ValueError, "尺寸"):
            self.merge("standard", 3, 5)
        change(paths[3], **data)
        source = self.output / data["video"]
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(self.media[0]),
                        "-y", "-an", "-c:v", "copy", str(source)], check=True)
        with self.assertRaisesRegex(ValueError, "音轨"):
            self.merge("standard", 3, 5)
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(self.media[0]),
                        "-y", "-c", "copy", "-movflags", "+faststart", str(source)], check=True)
        content = source.read_bytes()
        source.write_bytes(content[:len(content) * 3 // 4])
        with self.assertRaisesRegex(ValueError, "第 4 段"):
            self.merge("standard", 3, 5)
        source.unlink()
        with self.assertRaisesRegex(ValueError, "找不到分段"):
            self.merge("standard", 3, 5)
        paths[3].unlink()
        with self.assertRaisesRegex(ValueError, "没有完成记录"):
            self.merge("standard", 3, 5)
        self.assertEqual(list(self.destination.iterdir()), [])
        self.destination.rmdir()
        with self.assertRaisesRegex(ValueError, "MiniMax"):
            self.merge("standard", 1, 2)
        self.assertFalse(self.destination.exists())

    def test_auto_merge_preserves_previous_and_concurrent_exports(self):
        paths = self.make_chain(count=3)
        records = [json.loads(p.read_bytes()) for p in paths]
        prefix = self.destination / "完整三段"
        old = prefix.with_name(prefix.name + "_00001.mp4")
        old.write_bytes(b"previous assembly")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(lambda _: studio.merge_clips(records, prefix), range(2)))
        self.assertEqual({p.name for p in outputs}, {"完整三段_00002.mp4", "完整三段_00003.mp4"})
        self.assertEqual(old.read_bytes(), b"previous assembly")
        self.assertEqual(len(list(self.destination.iterdir())), 3)

    def test_failed_merge_leaves_no_partial_output(self):
        bad = self.output / "bad.mp4"
        bad.write_bytes(b"not a video")
        with self.assertRaisesRegex(RuntimeError, "分段合并失败"):
            studio.merge_clips([{"video": bad.name}], self.destination / "失败")
        self.assertEqual(list(self.destination.iterdir()), [])
