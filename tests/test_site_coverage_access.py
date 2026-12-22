"""Server-side local coverage authorization using only synthetic configuration."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import access
from test_site_coverage import schedule, write


class CoverageAccessTests(unittest.TestCase):
    def test_authorization_before_read(self):
        cfg = {"environment": "demo", "pilot_export": {}, "site_coverage_csv": "synthetic.csv"}
        with patch("site_coverage.load") as loader:
            for user, environment, pilot in [
                (access.User("synth_member","member","synth_reader"), "demo", {}),
                (access.User("synth_none","none",None), "demo", {}),
                (access.User("synth_admin","admin",None), "production", {}),
                (access.User("synth_admin","admin",None), "demo", None),
            ]:
                with self.subTest(role=user.role, environment=environment):
                    with self.assertRaises(PermissionError):
                        access.coverage_snapshot(user, dict(cfg, environment=environment, pilot_export=pilot))
            loader.assert_not_called()

    def test_local_config_and_optional_failure(self):
        admin = access.User("synth_admin","admin",None)
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"RAD_DATA_ENV":"demo"}):
            root=Path(directory)
            source=root/"site_coverage_plan.csv"
            config=root/"config.json"
            config.write_text(json.dumps({"environment":"demo","pilot_export":{},"site_coverage_csv":source.name}))
            cfg=access.load_config(config)
            self.assertEqual(cfg["site_coverage_csv"], str(source))
            snapshot,warning=access.coverage_snapshot(admin,cfg)
            self.assertIsNone(snapshot)
            self.assertTrue(warning)
            write(source,schedule())
            snapshot,warning=access.coverage_snapshot(admin,cfg)
            self.assertEqual(len(snapshot.rows),6)
            self.assertIsNone(warning)
            source.write_text("bad",encoding="utf-8")
            self.assertIsNone(access.coverage_snapshot(admin,cfg)[0])
            for bad in (None, "", [], {}, "\x00"):
                config.write_text(json.dumps({"environment":"demo","pilot_export":{},"site_coverage_csv":bad}))
                cfg=access.load_config(config)
                self.assertIsNone(access.coverage_snapshot(admin,cfg)[0])


if __name__=="__main__":
    unittest.main()
