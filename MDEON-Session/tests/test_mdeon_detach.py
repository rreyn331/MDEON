import os
import pty
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "usr/bin"


class DetachFromTerminalTests(unittest.TestCase):
    def test_terminal_launch_returns_prompt_and_child_survives(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "detached"
            script = (
                "import os, sys, time\n"
                f"sys.path.insert(0, {str(BIN)!r})\n"
                "from mdeon_detach import detach_from_terminal\n"
                "detach_from_terminal()\n"
                "time.sleep(0.1)\n"
                f"with open({str(marker)!r}, 'w') as output:\n"
                "    output.write(str(os.getsid(0)))\n"
            )
            master_fd, slave_fd = pty.openpty()
            try:
                process = subprocess.Popen(
                    [sys.executable, "-c", script],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    close_fds=True,
                )
                os.close(slave_fd)
                slave_fd = -1

                self.assertEqual(process.wait(timeout=5), 0)
                deadline = time.monotonic() + 5
                while (
                    (not marker.exists() or marker.stat().st_size == 0)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)

                self.assertTrue(marker.exists(), "detached child did not finish")
                self.assertTrue(marker.read_text().strip())
            finally:
                os.close(master_fd)
                if slave_fd >= 0:
                    os.close(slave_fd)

    def test_non_terminal_launch_does_not_fork(self):
        script = (
            "import os\n"
            f"sys.path.insert(0, {str(BIN)!r})\n"
            "from mdeon_detach import detach_from_terminal\n"
            "before = os.getpid()\n"
            "detach_from_terminal()\n"
            "print(f'{before}:{os.getpid()}')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", "import sys\n" + script],
            check=True,
            capture_output=True,
            text=True,
        )
        before_pid, after_pid = result.stdout.strip().split(":")
        self.assertEqual(before_pid, after_pid)


if __name__ == "__main__":
    unittest.main()
