"""常见误写逐行回放；只解析，从不调用后端。"""
from contextlib import redirect_stdout
import io
import re
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

from menkar.cli import main, parse
from menkar.output import Failure, render


class ReplayTests(unittest.TestCase):
    def test_replay(self):
        for row in Path(__file__).with_name("replay.tsv").read_text().splitlines():
            if not row or row.startswith("#"):
                continue
            command, expected = row.split("\t")
            argv = shlex.split(command)[1:]
            with self.subTest(command=command):
                output = io.StringIO()
                try:
                    with redirect_stdout(output):
                        name, arguments, host = parse(argv)
                except Failure as exc:
                    self.assertTrue(expected.startswith("hint "), exc.error)
                    result = exc.result()
                    self.assertEqual(result["error"]["code"], "USAGE")
                    self.assertIn(expected.removeprefix("hint "), render(result).splitlines()[1])
                    with redirect_stdout(output), patch("menkar.cli.execute", side_effect=AssertionError("回放不能调用后端")):
                        self.assertEqual(main(argv), 2)
                except SystemExit as exc:
                    self.assertEqual(expected, "help")
                    self.assertEqual(exc.code, 0)
                    self.assertIn("常用：", output.getvalue())
                    self.assertIn("参数", output.getvalue())
                else:
                    head, _, pairs = expected.partition(" " + name)
                    self.assertEqual(head, "ok", expected)
                    # 值里可以带空格：每个 key= 一直取到下一个 " key=" 之前。
                    for key, value in re.findall(r"(\w+)=(.*?)(?=\s+\w+=|$)", pairs.strip()):
                        actual = {**arguments, **host}[key]
                        actual = len(actual) if key in ("queries", "urls") else ",".join(actual) if isinstance(actual, list) else actual
                        self.assertEqual(str(actual), value)
