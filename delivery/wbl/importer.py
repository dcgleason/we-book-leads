"""Import a client's own customer list from CSV. This is the ONLY way a phone number enters the system.

Expected columns (header names are case-insensitive):
  first_name, last_name, phone, address, last_service_date (YYYY-MM-DD),
  serviced_last_30_days, open_complaint, unpaid_invoice  (yes/no, true/false, 1/0)
Optional: customer_id
"""
import csv
from pathlib import Path

from wbl import clock
from wbl.phone import normalize_us

TRUE = {"1", "y", "yes", "true", "t", "x"}


def _flag(value) -> int:
    return 1 if str(value or "").strip().lower() in TRUE else 0


def import_csv(conn, client_id: int, path: Path) -> dict:
    path = Path(path)
    stats = {"rows": 0, "imported": 0, "updated": 0, "bad_phone": 0, "duplicates_in_file": 0}
    seen = set()
    now = clock.iso(clock.now())
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        reader.fieldnames = [f.strip().lower() for f in (reader.fieldnames or [])]
        if "phone" not in reader.fieldnames:
            raise ValueError("CSV needs a 'phone' column")
        for row in reader:
            stats["rows"] += 1
            phone = normalize_us(row.get("phone", ""))
            if not phone:
                stats["bad_phone"] += 1
                continue
            if phone in seen:
                stats["duplicates_in_file"] += 1
                continue
            seen.add(phone)
            values = (
                (row.get("customer_id") or "").strip(),
                (row.get("first_name") or "").strip(),
                (row.get("last_name") or "").strip(),
                (row.get("address") or "").strip(),
                (row.get("last_service_date") or "").strip(),
                _flag(row.get("serviced_last_30_days")),
                _flag(row.get("open_complaint")),
                _flag(row.get("unpaid_invoice")),
                path.name,
                now,
            )
            existing = conn.execute("SELECT id FROM customers WHERE client_id = ? AND phone = ?",
                                    (client_id, phone)).fetchone()
            if existing:
                conn.execute("""UPDATE customers SET external_id=?, first_name=?, last_name=?, address=?,
                                last_service_date=?, serviced_last_30_days=?, open_complaint=?, unpaid_invoice=?,
                                source_file=?, imported_at=? WHERE id=?""", (*values, existing["id"]))
                stats["updated"] += 1
            else:
                conn.execute("""INSERT INTO customers (external_id, first_name, last_name, address, last_service_date,
                                serviced_last_30_days, open_complaint, unpaid_invoice, source_file, imported_at,
                                client_id, phone) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (*values, client_id, phone))
                stats["imported"] += 1
    return stats
