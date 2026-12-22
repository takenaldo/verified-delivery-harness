"""Export committed evidence snapshots from data/ledger.db (secret-free)."""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "ledger.db"


def export_table(name: str, out: Path) -> int:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(f"SELECT * FROM {name}")]
    con.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return len(rows)


if __name__ == "__main__":
    n1 = export_table("stage_runs", ROOT / "ledger" / "stage_runs.json")
    n2 = export_table("delivery_events", ROOT / "ledger" / "delivery_events.json")
    n3 = export_table("idempotent_deliveries", ROOT / "ledger" / "idempotent_deliveries.json")
    print(f"stage_runs={n1} delivery_events={n2} idempotent_deliveries={n3}")
