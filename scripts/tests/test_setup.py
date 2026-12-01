import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_setup_module():
    path = ROOT / "scripts" / "setup.py"
    spec = importlib.util.spec_from_file_location("market_analysis_setup", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SetupTest(unittest.TestCase):
    def test_blank_example_values_do_not_replace_generated_secrets(self) -> None:
        setup = load_setup_module()

        values = setup.merge_configuration(
            {
                "EDGE_INTERNAL_TOKEN": "",
                "DATA_INGESTION_INTERNAL_TOKEN": "   ",
                "RISK_REWARD_RATIO": "4.0",
            }
        )

        self.assertEqual(
            values["EDGE_INTERNAL_TOKEN"],
            setup.GENERATED_SECRETS["EDGE_INTERNAL_TOKEN"],
        )
        self.assertEqual(
            values["DATA_INGESTION_INTERNAL_TOKEN"],
            setup.GENERATED_SECRETS["DATA_INGESTION_INTERNAL_TOKEN"],
        )
        self.assertEqual(values["RISK_REWARD_RATIO"], "4.0")


if __name__ == "__main__":
    unittest.main()
