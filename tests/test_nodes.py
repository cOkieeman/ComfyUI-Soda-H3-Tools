import importlib.util
import pathlib
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


MODULE_PATH = pathlib.Path(__file__).parents[1] / "nodes.py"
SPEC = importlib.util.spec_from_file_location("soda_h3_nodes", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class SodaH3ProjectControlTests(unittest.TestCase):
    def setUp(self):
        self.output = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.output / "MiniMax").mkdir()
        folder = types.SimpleNamespace(get_output_directory=lambda: str(self.output))
        self.enterContext(patch.dict(sys.modules, {"folder_paths": folder}))

    def test_first_preview_segment(self):
        result = MODULE.SodaH3ProjectControl().build("demo", 1, "preview", "motion_only")
        self.assertEqual(
            result,
            (
                "demo",
                1,
                0,
                "MiniMax/demo_preview_0001",
                "",
                "MiniMax/demo_preview_clip",
                False,
                False,
                False,
            ),
        )

    def test_continuation_final_segment(self):
        result = MODULE.SodaH3ProjectControl().build(
            "demo-02", 12, "final", "motion_plus_reference"
        )
        self.assertEqual(result[2], 11)
        self.assertEqual(result[3], "MiniMax/demo-02_final_0012")
        self.assertEqual(result[4], "MiniMax/demo-02_final_clip_00011.safetensors")
        self.assertEqual(result[5], "MiniMax/demo-02_final_clip")
        self.assertTrue(result[6])
        self.assertTrue(result[7])
        self.assertTrue(result[8])

    def test_build_requires_existing_model_directory_and_safe_names(self):
        node = MODULE.SodaH3ProjectControl()
        for name in ("../demo", "demo/sub", r"demo\sub", "CON"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                node.build(name, 1, "preview")
        (self.output / "MiniMax").rmdir()
        with self.assertRaisesRegex(ValueError, "MiniMax"):
            node.build("demo", 1, "preview")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_rejects_path_characters(self):
        self.assertIsInstance(
            MODULE.SodaH3ProjectControl.VALIDATE_INPUTS(
                "../demo", 1, "preview", "motion_only"
            ),
            str,
        )

    def test_accepts_chinese_project_name(self):
        self.assertTrue(
            MODULE.SodaH3ProjectControl.VALIDATE_INPUTS(
                "短片_第一版", 1, "preview", "motion_only"
            )
        )

    def test_rejects_unknown_continuation_style(self):
        self.assertIsInstance(
            MODULE.SodaH3ProjectControl.VALIDATE_INPUTS(
                "demo", 2, "preview", "unknown"
            ),
            str,
        )


if __name__ == "__main__":
    unittest.main()
