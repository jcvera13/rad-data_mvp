"""Create fabricated staging inputs, a baseline month and overlapping correction."""
import hashlib
import json
from pathlib import Path

import pandas as pd
import make_historical_demo

OUT = Path(__file__).resolve().parent / "demo" / "generated" / "staging"


def main():
    OUT.mkdir(parents=True, exist_ok=False)
    make_historical_demo.OUT = OUT
    make_historical_demo.main()
    raw = pd.read_csv(OUT / "shipmg_historical_synthetic.csv", dtype=str, keep_default_na=False)
    baseline = raw[raw["ReportDate"].str.startswith("2026-11")].copy()
    corrected = raw.copy()
    corrected.loc[corrected.index[0], "WorkUnits"] = "3.5"
    # Independent count for these fabricated producer fixtures; never infer completeness for real data.
    for name, frame, end, gen in (("baseline", baseline, "2026-11-30", "2026-12-10T00:00:00Z"),
                                  ("overlap", corrected, "2026-12-31", "2026-12-11T00:00:00Z")):
        csv = OUT / (name + ".csv")
        frame.to_csv(csv, index=False, encoding="utf-8-sig")
        meta = {"schema_version": "historical-v1", "issuer": "synthetic-fixture", "start": "2026-11-01",
                "end": end, "complete_window": True, "generated_at": gen, "rows": len(frame),
                "sha256": hashlib.sha256(csv.read_bytes()).hexdigest()}
        (OUT / (name + ".manifest.json")).write_text(json.dumps(meta, indent=2))
    cfg = json.loads((OUT / "historical_csv_config.json").read_text())
    cfg["database"] = "stage.db"
    cfg["historical_staging"] = True
    cfg["pilot_export"]["allow_synthetic_csv_upload"] = False
    cfg["pilot_export"]["staging_issuer"] = "synthetic-fixture"
    (OUT / "staging_config.json").write_text(json.dumps(cfg, indent=2))
    print("Created synthetic baseline, overlapping correction, manifests and staging configuration.")


if __name__ == "__main__":
    main()
