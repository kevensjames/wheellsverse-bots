"""The orjson stand-in (orjson.py in the repo root) must load first and act like orjson
for the calls chromadb, discord.py, curl_cffi and duckduckgo_search make."""
import dataclasses
import datetime
import enum
import importlib.util
import json
import pathlib
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orjson_stand_in", ROOT / "orjson.py")
sj = importlib.util.module_from_spec(_spec)
import sys  # noqa: E402
sys.modules["orjson_stand_in"] = sj
_spec.loader.exec_module(sj)


class StandIn(unittest.TestCase):
    def test_repo_root_wins_the_import(self):
        found = importlib.util.find_spec("orjson")
        self.assertEqual(pathlib.Path(found.origin).resolve(), ROOT / "orjson.py")

    def test_no_compiled_code_and_no_third_party_import(self):
        src = (ROOT / "orjson.py").read_text()
        self.assertNotIn("import numpy", src)
        self.assertTrue(sj.__file__.endswith(".py"))

    def test_discord_calls(self):
        payload = {"op": 2, "d": {"token": "x", "intents": 53608447, "large": 250,
                                  "text": "héllo 🧠 \"q\"\n", "none": None, "ok": True}}
        text = sj.dumps(payload).decode("utf-8")          # discord.utils._to_json
        self.assertNotIn(" :", text)
        self.assertEqual(sj.loads(text), payload)         # discord.utils._from_json

    def test_duckduckgo_calls(self):
        self.assertEqual(sj.dumps({"a": [1, 2]}, option=sj.OPT_INDENT_2).decode(),
                         '{\n  "a": [\n    1,\n    2\n  ]\n}')
        self.assertEqual(sj.loads(b'{"results":[{"t":1.5}]}'), {"results": [{"t": 1.5}]})

    def test_chromadb_and_curl_cffi_calls(self):
        for body in (b'{"error":"x"}', bytearray(b'{"error":"x"}'), memoryview(b'{"error":"x"}'),
                     '{"error":"x"}'):
            self.assertEqual(sj.loads(body), {"error": "x"})

    def test_bad_input_raises_the_error_callers_catch(self):
        for bad in (b"", b"{", b'{"a":NaN}', b"Infinity", b"\xff\xfe", "nope", 5, None,
                    b"[" * 200000, b"1" * 5000):
            with self.assertRaises(sj.JSONDecodeError):
                sj.loads(bad)
        self.assertTrue(issubclass(sj.JSONDecodeError, json.JSONDecodeError))
        self.assertTrue(issubclass(sj.JSONDecodeError, ValueError))

    def test_types_and_edges(self):
        class Color(enum.Enum):
            RED = "red"

        @dataclasses.dataclass
        class Point:
            x: int
            _hidden: int = 1

        u = uuid.UUID(int=7)
        out = sj.loads(sj.dumps({"c": Color.RED, "p": Point(3), "u": u, "nan": float("nan"),
                                 "d": datetime.date(2026, 12, 25), "t": (1, "a", 2.5)}))
        self.assertEqual(out, {"c": "red", "p": {"x": 3}, "u": str(u), "nan": None,
                               "d": "2026-12-25", "t": [1, "a", 2.5]})
        self.assertEqual(sj.dumps({1: "a"}, option=sj.OPT_NON_STR_KEYS), b'{"1":"a"}')
        for bad in ({1: "a"}, object(), "\ud800"):
            with self.assertRaises(sj.JSONEncodeError):
                sj.dumps(bad)
        with self.assertRaises(sj.JSONEncodeError):
            sj.dumps({}, option=sj.OPT_UTC_Z)

    def test_shapes_behind_the_published_overflows(self):
        deep = []
        for _ in range(250):
            deep = [deep]
        self.assertEqual(sj.loads(sj.dumps(deep)), deep)
        for _ in range(10):
            deep = [deep]
        with self.assertRaises(sj.JSONEncodeError):
            sj.dumps(deep)
        mixed = ["s" * n for n in range(300)] + [1.2345678901234567e-300] * 500
        self.assertEqual(sj.loads(sj.dumps(mixed)), mixed)

    def test_keys_are_never_swapped(self):
        body = {f"key{i}": i for i in range(5000)}
        for _ in range(3):
            self.assertEqual(sj.loads(sj.dumps(body)), body)


if __name__ == "__main__":
    unittest.main()
