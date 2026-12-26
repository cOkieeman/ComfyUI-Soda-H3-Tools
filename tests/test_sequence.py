import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).parent
PLUGIN = HERE.parent
package = types.ModuleType('soda_sequence_test')
package.__path__ = [str(PLUGIN)]
sys.modules[package.__name__] = package
folder = types.ModuleType('folder_paths')
sys.modules['folder_paths'] = folder
for name in ('studio', 'teacher'):
    spec = importlib.util.spec_from_file_location(f'{package.__name__}.{name}', PLUGIN / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
teacher = module
studio = sys.modules[package.__name__ + '.studio']


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.destination = self.output / "MiniMax"
        self.destination.mkdir()
        self.enterContext(patch.object(folder, "get_output_directory", return_value=str(self.output), create=True))
        self.allocate = self.enterContext(patch.object(
            folder, "get_save_image_path", side_effect=self.allocate_video, create=True))
        api = types.ModuleType("comfy_api.latest")
        api.Types = types.SimpleNamespace(VideoContainer=str, VideoCodec=str)
        self.enterContext(patch.dict(sys.modules, {
            "comfy_api": types.ModuleType("comfy_api"), "comfy_api.latest": api,
        }))
        self.video = types.SimpleNamespace(
            get_dimensions=lambda: (544, 704),
            save_to=lambda path, **kwargs: Path(path).write_bytes(b"unit-test-video"),
        )
        self.merge = self.enterContext(patch.object(
            studio, "merge_clips", side_effect=lambda records, prefix: prefix.with_name(prefix.name + "_00001.mp4")))
        self.args = dict(project='练习', segment=1, upscale=False, width=544, height=704, upscale_mp=0.8)
        image = Mock(shape=(1, 704, 544, 3))
        image.detach.return_value.cpu.return_value.contiguous.return_value.numpy.return_value.tobytes.return_value = b"image"
        self.plan = dict(common="共用", shots=[dict(prompt=f"第{i}段", seconds=5) for i in range(1, 4)])
        self.studio_args = dict(plan=self.plan, image=image, project="练习", take=2, stage="preview",
                                megapixels="0.4", seed=123, attention="standard")

    def allocate_video(self, prefix, output_dir, width, height):
        self.assertEqual(Path(output_dir), self.output)
        self.assertEqual(prefix, f"MiniMax/{Path(prefix).name}")
        self.assertTrue(self.destination.is_dir())
        filename = Path(prefix).name
        counter = 1 + sum(1 for _ in self.destination.glob(filename + "_*_.mp4"))
        return self.destination, filename, counter, "MiniMax", prefix

    def control(self):
        return teacher.SodaH3TeacherControl().build(**self.args)

    def studio_control(self, segment, **overrides):
        return studio.SodaH3Studio().build(segment=segment, **{**self.studio_args, **overrides})

    def save(self, control, *, is_studio=False):
        segment, load_path, save_prefix, receipt = (
            (control[1], control[4], control[5], control[15]) if is_studio
            else (control[0], control[2], control[3], control[5])
        )
        self.assertEqual(save_prefix, f"MiniMax/{Path(save_prefix).name}")
        if segment > 1:
            self.assertEqual(load_path, f"{save_prefix}_{segment-1:05d}.safetensors")
        else:
            self.assertEqual(load_path, "")
        latent = self.output / f"{save_prefix}_{segment:05d}.safetensors"
        latent.write_bytes(b"unit-test-latent")
        saver = studio.SodaH3Save() if is_studio else teacher.SodaH3TeacherSave()
        result = saver.save(self.video, str(latent), receipt)
        record = self.output / f"{save_prefix}_{segment:05d}.soda.json"
        return json.loads(record.read_bytes()), result

    def record(self, segment):
        self.args['segment'] = segment
        return self.save(self.control())[0]

    def test_first_segment_needs_no_previous_file_or_decode(self):
        self.assertEqual(self.control()[1], 0)
        self.assertEqual(teacher.SodaH3PreviousDecode().decode(None, None, None), (None, None))

    def test_previous_decode_splits_loaded_and_live_av_without_mutation(self):
        video, audio = object(), object()
        class Nested:
            is_nested = True
            def unbind(self): return video, audio
        video_node = types.SimpleNamespace(VAEDecode=lambda: types.SimpleNamespace(
            decode=lambda vae, samples: (samples['samples'],)))
        audio_node = types.SimpleNamespace(VAEDecodeAudio=types.SimpleNamespace(
            execute=lambda vae, samples: (samples['samples'],)))
        with patch.dict(sys.modules, {'nodes': video_node, 'comfy_extras': types.ModuleType('comfy_extras'), 'comfy_extras.nodes_audio': audio_node}):
            for samples in ([video, audio], (video, audio), Nested()):
                latent = {'samples': samples}
                result = teacher.SodaH3PreviousDecode().decode(latent, None, None)
                self.assertEqual(result, (video, audio))
                self.assertIs(latent['samples'], samples)
            with self.assertRaisesRegex(ValueError, '两个流'):
                teacher.SodaH3PreviousDecode().decode({'samples': [video]}, None, None)

    def test_order_and_successful_three_segment_chain(self):
        self.args['segment'] = 2
        with self.assertRaisesRegex(ValueError, '先用同一项目'): self.control()
        one = self.record(1)
        two = self.record(2)
        self.args['segment'] = 3
        three = json.loads(self.control()[-1])
        self.assertEqual(three['signatures'][:2], [one['signature'], two['signature']])

    def test_saver_always_flattens_segments_and_auto_merge(self):
        for flag, label in ((None, "默认"), (False, "旧开关关闭"), (True, "旧开关开启")):
            with self.subTest(flat_videos=flag):
                self.args["project"] = label
                if flag is not None:
                    self.args["flat_videos"] = flag
                self.merge.reset_mock()
                prefix = f"MiniMax/{label}_standard"
                for segment in range(1, 4):
                    self.args["segment"] = segment
                    control = self.control()
                    self.assertEqual(control[3], prefix + "_clip")
                    data, result = self.save(control)
                    filename = f"{label}_standard_{segment:04d}_00001_.mp4"
                    preview = result["ui"]["images"][0]
                    self.assertEqual(preview["subfolder"], "MiniMax")
                    self.assertEqual(preview["filename"], filename)
                    self.assertEqual(data["video"], f"MiniMax/{filename}")
                    self.assertTrue((self.output / data["video"]).is_file())
                self.merge.assert_called_once()
                records, actual_prefix = self.merge.call_args.args
                self.assertEqual(actual_prefix, self.output / f"{prefix}_完整三段")
                self.assertEqual([r["video"] for r in records],
                                 [f"{prefix}_{i:04d}_00001_.mp4" for i in range(1, 4)])
                preview = result["ui"]["images"][1]
                self.assertEqual(preview["filename"], f"{label}_standard_完整三段_00001.mp4")
                self.assertEqual(preview["subfolder"], "MiniMax")
                self.assertEqual(list(self.output.iterdir()), [self.destination])
                self.assertTrue(all(p.is_file() for p in self.destination.iterdir()))

    def test_no_save_or_directory_creation_with_missing_model_root_or_old_receipt(self):
        data = json.loads(self.control()[-1])
        saver = studio.SodaH3Save()
        for invalid in (dict(data, schema=1, video_root="MiniMax/old/project"),
                        dict(data, root="MiniMax/old/project"),
                        dict(data, project=r"old\project")):
            with self.assertRaises(ValueError):
                saver.save(self.video, "unused", json.dumps(invalid))
        self.destination.rmdir()
        for call in (self.control, lambda: self.studio_control(1),
                     lambda: saver.save(self.video, "unused", json.dumps(data))):
            with self.assertRaisesRegex(ValueError, "MiniMax"):
                call()
        self.allocate.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_studio_same_settings_rerender_requires_a_new_second_segment(self):
        first = self.studio_control(1)
        prefix = "MiniMax/练习_preview_v002"
        self.assertEqual(first[3:6], (prefix + "_0001", "", prefix + "_clip"))
        one, _ = self.save(first, is_studio=True)
        two, _ = self.save(self.studio_control(2), is_studio=True)
        stale_third = self.studio_control(3)
        new_one, _ = self.save(self.studio_control(1), is_studio=True)
        self.assertEqual(one["config_signature"], new_one["config_signature"])
        self.assertNotEqual(one["signature"], new_one["signature"])
        self.assertNotEqual(one["video"], new_one["video"])
        self.assertTrue((self.output / one["video"]).is_file())
        with self.assertRaisesRegex(ValueError, "第 2 段仍接着旧结果"):
            self.studio_control(3)
        with self.assertRaisesRegex(ValueError, "仍接着旧结果"):
            self.save(stale_third, is_studio=True)
        self.merge.assert_not_called()
        self.assertFalse((self.destination / "练习_preview_v002_clip_00003.soda.json").exists())

        new_two, _ = self.save(self.studio_control(2), is_studio=True)
        self.assertNotEqual(two["signature"], new_two["signature"])
        with self.assertRaisesRegex(ValueError, "仍接着旧结果"):
            self.save(stale_third, is_studio=True)
        three, result = self.save(self.studio_control(3), is_studio=True)
        self.assertEqual(three["signatures"], [new_one["signature"], new_two["signature"], three["signature"]])
        self.merge.assert_called_once_with([new_one, new_two, three], self.output / (prefix + "_完整三段"))
        self.assertEqual([p["subfolder"] for p in result["ui"]["images"]], ["MiniMax", "MiniMax"])
        self.assertEqual(list(self.output.iterdir()), [self.destination])
        self.assertTrue(all(p.is_file() for p in self.destination.iterdir()))

    def test_studio_config_checks_only_rendered_shots_and_isolates_stage_and_take(self):
        self.save(self.studio_control(1), is_studio=True)
        self.plan["shots"][1]["prompt"] = "修改尚未生成的第二段"
        self.assertIn("修改尚未生成的第二段", self.studio_control(2)[9])
        for override in (dict(take=3), dict(stage="final")):
            with self.assertRaisesRegex(ValueError, "尚未完整保存"):
                self.studio_control(2, **override)
        with self.assertRaisesRegex(ValueError, "第 1 段与当前设置不一致"):
            self.studio_control(2, seed=999)
        self.plan["shots"][0]["prompt"] = "改过的第一段"
        with self.assertRaisesRegex(ValueError, "第 1 段与当前设置不一致"):
            self.studio_control(2)

    def test_saving_the_same_prepared_first_segment_again_invalidates_second(self):
        prepared = self.studio_control(1)
        first, _ = self.save(prepared, is_studio=True)
        self.save(self.studio_control(2), is_studio=True)
        repeated, _ = self.save(prepared, is_studio=True)
        self.assertNotEqual(first["signature"], repeated["signature"])
        with self.assertRaisesRegex(ValueError, "第 2 段仍接着旧结果"):
            self.studio_control(3)

    def test_predecessor_replaced_during_encoding_blocks_receipt_and_merge(self):
        self.save(self.studio_control(1), is_studio=True)
        second, _ = self.save(self.studio_control(2), is_studio=True)
        third = self.studio_control(3)
        encode = self.video.save_to

        def replace_second(path, **kwargs):
            encode(path, **kwargs)
            second["signature"] = second["signatures"][-1] = "new-second"
            record = self.output / f"{second['root']}_clip_00002.soda.json"
            record.write_text(json.dumps(second), encoding="utf-8")

        self.video.save_to = replace_second
        with self.assertRaisesRegex(ValueError, "前段已重做"):
            self.save(third, is_studio=True)
        self.assertFalse((self.output / f"{second['root']}_clip_00003.soda.json").exists())
        self.merge.assert_not_called()

    def test_rerendered_first_requires_rerendering_second(self):
        self.record(1); self.record(2); self.record(1)
        self.args['segment'] = 3
        with self.assertRaisesRegex(ValueError, '仍接着旧结果'): self.control()

    def test_dimensions_and_modes_cannot_mix(self):
        self.record(1); self.args['segment'] = 2
        self.args['width'] = 576
        with self.assertRaisesRegex(ValueError, '尺寸不同'): self.control()
        self.args['width'] = 544; self.args['upscale'] = True
        with self.assertRaisesRegex(ValueError, '先用同一项目'): self.control()

    def test_interrupted_save_is_not_a_valid_predecessor(self):
        data = self.record(1)
        studio.output_path(f"{data['root']}_clip_00001.safetensors").write_bytes(b'overwritten')
        self.args['segment'] = 2
        with self.assertRaisesRegex(ValueError, '保存中断'): self.control()

    def test_upscale_alignment_matches_upstream(self):
        self.args['upscale'] = True
        d = json.loads(self.control()[-1])['dimensions']
        self.assertEqual(d, [800, 1056])

    def test_paths_reject_windows_reserved_names(self):
        for value in ['../x', 'NUL', 'CON.txt', 'x/y', '']:
            self.args['project'] = value
            with self.assertRaises(ValueError): self.control()

if __name__ == '__main__': unittest.main(verbosity=2)
