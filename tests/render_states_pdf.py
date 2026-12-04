"""Prueba de PDF con planillas reales del checkout; nunca envía correo."""
import argparse
import calendar
from datetime import datetime, timedelta
from pathlib import Path
import sys

import xlrd
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import alertas_estados as alerts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cutoff = None
    for path in sorted((ROOT / "data").glob("AVAL_????_??.xls"), reverse=True):
        book = xlrd.open_workbook(path)
        try:
            days = []
            for unit in alerts.UNITS:
                sheet = book.sheet_by_name(f"{unit}-EST_REMUN")
                for r in range(3, sheet.nrows):
                    if sheet.cell_type(r, 0) == xlrd.XL_CELL_DATE and any(sheet.cell_value(r, c) for c in range(2, 26)):
                        days.append(xlrd.xldate_as_datetime(sheet.cell_value(r, 0), book.datemode).date())
            if days:
                cutoff = max(days)
                break
        finally:
            book.release_resources()
    if cutoff is None:
        raise RuntimeError("No hay estados operativos para verificar el PDF")
    now = datetime.combine(cutoff + timedelta(days=1), datetime.min.time(), tzinfo=alerts.ARG)
    pdf = alerts.render_states_pdf({"cutoff": cutoff.isoformat()}, now, ROOT / "data")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(pdf)
    reader = PdfReader(args.output)
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert 5 <= len(reader.pages) <= 8, f"Cantidad inesperada de páginas: {len(reader.pages)}"
    assert "TG21" not in text, "TG21 no debe figurar en el adjunto"
    for unit in ("TG22", "TG23", "TV11", "TV12"):
        assert unit in text, f"Falta la grilla de {unit}"
    assert cutoff.strftime("%d/%m/%Y") in text
    last_day = calendar.monthrange(cutoff.year, cutoff.month)[1]
    assert f"{last_day:02d}-{cutoff.month:02d}" in reader.pages[-1].extract_text(), "La grilla final quedó cortada"
    print(f"PDF verificado: {len(reader.pages)} páginas, cuatro máquinas, corte {cutoff}, sin envío de correo.")


if __name__ == "__main__":
    main()
