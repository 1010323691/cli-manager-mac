import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cli_manager import store


class StateRootTest(unittest.TestCase):
    def test_default_and_override(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            with patch.dict(os.environ, HOME=str(home), CLI_MANAGER_STATE=""):
                self.assertEqual(store.default_state_root(), home / ".cli-manager")
                (home / ".cli-delegate-v2").mkdir()
                self.assertEqual(store.default_state_root(), home / ".cli-manager")
                os.environ["CLI_MANAGER_STATE"] = str(home / "custom")
                self.assertEqual(store.default_state_root(), home / "custom")
