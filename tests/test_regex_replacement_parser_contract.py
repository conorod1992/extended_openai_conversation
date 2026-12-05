"""Exercise the shipped regex worker on each CPython without importing HA."""

import ast
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest


def _worker_source():
    path = (
        Path(__file__).resolve().parents[1]
        / "custom_components/extended_openai_conversation_responses/regex_execution.py"
    )
    module = ast.parse(path.read_text(encoding="utf-8"))
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "_REGEX_WORKER"
            for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("Shipped speech regex worker was not found")


class ReplacementParserContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _worker_source()

    def run_worker(self, pattern, replacement, text, limit=4096):
        job = {
            "op": "sub_many",
            "items": [{"index": 0, "pattern": pattern, "replacement": replacement}],
            "text": text,
            "max_output_chars": limit,
        }
        child = subprocess.run(
            [sys.executable, "-I", "-c", self.source],
            input=json.dumps(job),
            text=True,
            capture_output=True,
            check=True,
            timeout=5,
        )
        return json.loads(child.stdout)

    def test_supported_template_pieces_match_public_re_sub(self):
        cases = [
            (r"(?P<word>\w+)", r"[\g<word>]", "déjà vu"),
            (r"(x)(y)?", r"\2-\1", "x xy xx"),
            (r"x*", r"<\g<0>>", "xyxx"),
            (r"(a)", r"\g<0>\n\\\141", "a b a"),
            (r"[.]?", "", "1.5 °C"),
            (r"(?=a)", "-", "aa ba"),
            (r"a", r"\n", "no match"),
        ]
        for pattern, replacement, text in cases:
            with self.subTest(pattern=pattern, replacement=replacement):
                expected = re.sub(pattern, replacement, text)
                self.assertEqual(
                    self.run_worker(pattern, replacement, text),
                    {"text": expected, "invalid": [], "overflow": False},
                )

    def test_invalid_template_fails_even_without_a_matching_input(self):
        for replacement in (r"\2", r"\g<unknown>", r"\q"):
            with self.subTest(replacement=replacement):
                with self.assertRaises((re.error, IndexError)):
                    re.sub("(match)", replacement, "no hits")
                result = self.run_worker("(match)", replacement, "no hits")
                self.assertEqual(result["text"], "no hits")
                self.assertEqual(result["invalid"][0][0], 0)
                self.assertFalse(result["overflow"])

    def test_large_backreference_expansion_is_rejected_before_publication(self):
        text = "a" * 1024
        result = self.run_worker(r"(a+)", r"\1\1\1", text, limit=2048)
        self.assertEqual(result, {"text": text, "invalid": [], "overflow": True})


if __name__ == "__main__":
    unittest.main()
