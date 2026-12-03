from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import unittest

from topk.query import MODES

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "data" / "sample.csv"


class LiveTests(unittest.TestCase):
    @staticmethod
    def _stop(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()

    def _start(self, stack, *args):
        process = subprocess.Popen(
            [sys.executable, "-m", "topk", *args, "--bind", "127.0.0.1:0", "--timeout", "3"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        stack.callback(self._stop, process)
        ready = process.stdout.readline().strip()
        self.assertTrue(ready.startswith("READY "), ready or "service failed at startup")
        return ready.split()[1], process

    def _request(self, address, mode, k=4):
        return subprocess.run(
            [sys.executable, "-m", "topk", "request", "--connect", address, "--mode", mode,
             "--k", str(k), "--verify", str(SAMPLE), "--timeout", "3"],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )

    def test_independent_processes_all_modes_match(self):
        with ExitStack() as stack:
            upstreams = []
            for source in range(3):
                endpoint, _ = self._start(
                    stack, "source", "--input", str(SAMPLE), "--id", str(source)
                )
                upstreams.extend(("--upstream", endpoint))
            switch, _ = self._start(stack, "switch", *upstreams)
            for mode in MODES:
                with self.subTest(mode=mode):
                    response = self._request(switch, mode)
                    self.assertEqual(response.returncode, 0, response.stderr)
                    result = json.loads(response.stdout)
                    self.assertTrue(result["exact"])
                    self.assertEqual([row["score"] for row in result["result"]], [100, 13, 13, 13])
            empty = self._request(switch, "progressive", k=0)
            self.assertEqual(empty.returncode, 0, empty.stderr)
            self.assertEqual(json.loads(empty.stdout)["result"], [])

    def test_unavailable_or_repeated_source_fails_without_partial_result(self):
        with ExitStack() as stack:
            first, source = self._start(stack, "source", "--input", str(SAMPLE), "--id", "0")
            repeated, _ = self._start(stack, "source", "--input", str(SAMPLE), "--id", "0")
            switch, _ = self._start(stack, "switch", "--upstream", first,
                                    "--upstream", repeated)
            duplicate = self._request(switch, "central")
            self.assertEqual(duplicate.returncode, 2)
            self.assertFalse(duplicate.stdout)
            self._stop(source)
            failed = self._request(switch, "progressive")
            self.assertEqual(failed.returncode, 2)
            self.assertFalse(failed.stdout)


if __name__ == "__main__":
    unittest.main()
