"""Alertas después de descargar y publicar las planillas AVAL.

Sin --send solo analiza datos locales: no consulta GitHub ni envía correos.
El envío utiliza la cuenta SMTP ya configurada en update_aval.yml.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import smtplib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import xlrd

ROOT = Path(__file__).resolve().parents[1]
ARG = ZoneInfo("America/Argentina/Buenos_Aires")
# TG21 está permanentemente indisponible y queda fuera de estas alertas.
UNITS = ("AVALTG22", "AVALTG23", "AVALTV11", "AVALTV12")
SOURCES = ("ESTADO_OPE", "EST_REMUN")
RECIPIENT = os.environ.get("AVAL_ALERT_TO", "").strip()
SENDER = os.environ.get("AVAL_ALERT_FROM", "").strip()
STATE_PATH = "data/.operating_alerts_state.json"
DASHBOARD = os.environ.get("AVAL_DASHBOARD_URL", "").strip()


def normalize(value):
    return str(value or "").strip().lower().replace("–", "-").replace("−", "-")


def unavailable(value):
    # Se informa el código exacto, sin inventar una causa de indisponibilidad.
    return normalize(value).startswith("i-")


def read_sheet(sheet, datemode, year, month, today):
    """Valida el esquema real Fecha/Dow/1..24 y conserva blancos como desconocidos."""
    if sheet.ncols < 26 or sheet.nrows < 3:
        raise ValueError(f"Hoja incompleta: {sheet.name}")
    if str(sheet.cell_value(2, 0)).strip().lower() != "fecha":
        raise ValueError(f"Cabecera de fecha inesperada: {sheet.name}")
    if [sheet.cell_value(2, c) for c in range(2, 26)] != list(range(1, 25)):
        raise ValueError(f"Cabecera horaria inesperada: {sheet.name}")
    rows = {}
    for r in range(3, sheet.nrows):
        raw = sheet.cell_value(r, 0)
        if raw == "":
            continue
        if sheet.cell_type(r, 0) != xlrd.XL_CELL_DATE:
            raise ValueError(f"Fecha no válida en {sheet.name}, fila {r + 1}")
        day = xlrd.xldate_as_datetime(raw, datemode).date()
        if (day.year, day.month) != (year, month):
            raise ValueError(f"Fecha {day} fuera del período del archivo: {sheet.name}")
        if day >= today:
            # Los partes son postoperativos: no alertar horas futuras o aún no cerradas.
            continue
        hours = [normalize(sheet.cell_value(r, c)) for c in range(2, 26)]
        if not any(hours):
            continue
        if day in rows:
            raise ValueError(f"Fecha duplicada {day} en {sheet.name}")
        rows[day] = hours
    return rows


def intervals(hours):
    """Convierte las columnas H1..H24 en intervalos; H1 es 00:00–01:00."""
    result = []
    start = 0
    while start < len(hours):
        code = hours[start]
        end = start + 1
        while end < len(hours) and hours[end] == code:
            end += 1
        if unavailable(code):
            result.append({"start": start, "end": end, "code": code})
        start = end
    return result


def analyze(data_dir, today):
    periods = [(today.year, today.month)]
    if today.day <= 5:
        previous = today.replace(day=1) - timedelta(days=1)
        periods.append((previous.year, previous.month))
    snapshots = {}
    for year, month in periods:
        path = data_dir / f"AVAL_{year}_{month:02d}.xls"
        if not path.is_file():
            raise ValueError(f"Falta la planilla descargada: {path.name}")
        with path.open("rb") as stream:
            if stream.read(8) != bytes.fromhex("d0cf11e0a1b11ae1"):
                raise ValueError(f"No es una planilla XLS OLE válida: {path.name}")
        book = xlrd.open_workbook(path)
        try:
            for unit in UNITS:
                for source in SOURCES:
                    name = f"{unit}-{source}"
                    if name not in book.sheet_names():
                        raise ValueError(f"Falta hoja requerida {name} en {path.name}")
                    rows = read_sheet(book.sheet_by_name(name), book.datemode, year, month, today)
                    for day, hours in rows.items():
                        snapshots.setdefault(day, {})[(unit, source)] = hours
        finally:
            book.release_resources()
    if not snapshots:
        raise ValueError("No hay una fecha operativa informada en las planillas actualizadas")
    cutoff = max(snapshots)
    current = snapshots[cutoff]
    alerts, warnings = [], []
    for unit in UNITS:
        # Agrupar las dos fuentes si registran exactamente el mismo tramo y código.
        grouped = {}
        for source in SOURCES:
            hours = current.get((unit, source))
            if hours is None:
                warnings.append(f"{unit}: falta {source} para {cutoff.isoformat()}")
                continue
            missing = [str(i + 1) for i, value in enumerate(hours) if not value]
            if missing:
                warnings.append(f"{unit} {source}: sin dato en H{', H'.join(missing)}")
            for item in intervals(hours):
                key = (item["start"], item["end"], item["code"])
                grouped.setdefault(key, []).append(source)
        for (start, end, code), sources in grouped.items():
            alerts.append({"unit": unit, "start": start, "end": end, "code": code, "sources": sources})
    payload = {"cutoff": cutoff.isoformat(), "alerts": alerts, "warnings": warnings}
    payload["snapshot"] = hashlib.sha256(json.dumps(
        [[u, source, current.get((u, source))] for u in UNITS for source in SOURCES],
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return payload


def build_message(report, now):
    if not RECIPIENT or not SENDER:
        raise RuntimeError("Configurar AVAL_ALERT_TO y AVAL_ALERT_FROM antes de enviar")
    cutoff = date.fromisoformat(report["cutoff"])
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = RECIPIENT
    message["Date"] = format_datetime(now)
    message["Subject"] = f"Alto Valle | Alerta de indisponibilidades | {cutoff:%d/%m/%Y}"
    key = f"{now.date()}:{report['snapshot']}:{RECIPIENT}"
    message["Message-ID"] = f"<ctaval-alerts-{hashlib.sha256(key.encode()).hexdigest()}@gmail.com>"
    lines = ["Se registraron indisponibilidades en los estados de Alto Valle.",
             f"Revisión: {now:%d/%m/%Y %H:%M} (Argentina).",
             f"Último día informado: {cutoff:%d/%m/%Y}.", ""]
    if cutoff < now.date() - timedelta(days=1):
        lines += ["El último parte disponible tiene más de un día de demora. Se informa el estado registrado al corte, no el estado en tiempo real.", ""]
    for alert in report["alerts"]:
        if alert["unit"] not in UNITS:
            continue
        lines.append(f"{alert['unit']} | {alert['code']} | "
                     f"{alert['start']:02d}:00 a {alert['end']:02d}:00 "
                     f"({alert['end'] - alert['start']} h) | {' / '.join(alert['sources'])}")
    lines += ["", "Las horas son las registradas en el último día informado. Un tramo puede haber finalizado antes del cierre de ese día.",
              "Se repite el aviso en cada actualización diaria mientras el último parte registre indisponibilidades.",
              "Los códigos se reproducen de la fuente; no implican una validación de su causa ni de su corrección."]
    if report["warnings"]:
        lines += ["", "Datos incompletos:", *report["warnings"]]
    if DASHBOARD:
        lines += ["", f"Tablero: {DASHBOARD}"]
    message.set_content("\n".join(lines))
    return message


def operating_pdf_html(report, now, data_dir):
    """Renderiza la sección Estado Operativo con las mismas grillas del tablero.

    Usa el XLS ya descargado y el corte exacto de la alerta; no requiere sesión
    de ChatGPT, GitHub Pages, peticiones HTTP ni dependencias de un CDN.
    """
    from html import escape
    cutoff = date.fromisoformat(report["cutoff"])
    path = Path(data_dir) / f"AVAL_{cutoff.year}_{cutoff.month:02d}.xls"
    book = xlrd.open_workbook(path)
    canonical = {"cop": "COP", "coe": "COE", "arr": "Arr", "gen": "GEN", "cmb": "CMB"}
    sheets = {}
    try:
        for unit in UNITS:
            name = f"{unit}-EST_REMUN"
            if name not in book.sheet_names():
                raise ValueError(f"Falta hoja {name} para el PDF")
            rows = read_sheet(book.sheet_by_name(name), book.datemode,
                              cutoff.year, cutoff.month, now.date())
            sheets[name] = [{"fecha": day.isoformat(),
                             "h": [canonical.get(v, v) if v else None for v in hours]}
                            for day, hours in sorted(rows.items()) if day <= cutoff]
    finally:
        book.release_resources()
    months = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio",
              "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre")
    payload = {"month": f"{cutoff.year}_{cutoff.month:02d}", "sheets": sheets}
    document = (ROOT / "scripts" / "estado_operativo_pdf.html").read_text(encoding="utf-8")
    replacements = {
        "__OPERATING_DATA__": json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"),
        "__MONTH_LABEL__": escape(f"{months[cutoff.month - 1]} {cutoff.year}"),
        "__CUTOFF__": cutoff.strftime("%d/%m/%Y"),
        "__GENERATED__": now.strftime("%d/%m/%Y %H:%M"),
    }
    for token, value in replacements.items():
        document = document.replace(token, value)
    return document


def render_states_pdf(report, now, data_dir):
    from playwright.sync_api import sync_playwright
    document = operating_pdf_html(report, now, data_dir)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, timeout=30000)
        try:
            page = browser.new_page(viewport={"width": 1150, "height": 850}, locale="es-AR")
            page.set_default_timeout(30000)
            # Un documento local completo: no navega a un tablero privado.
            page.route("**/*", lambda route: route.abort())
            page.set_content(document, wait_until="load", timeout=30000)
            page.wait_for_function("document.body.dataset.rendered === 'true'", timeout=10000)
            page.emulate_media(media="print")
            pdf = page.pdf(format="A4", landscape=True, print_background=True,
                           prefer_css_page_size=True, display_header_footer=True,
                           header_template='<div style="font:9px Arial;color:#788495;width:100%;text-align:center">Aconcagua Energía · Alto Valle · Estados operativos</div>',
                           footer_template='<div style="font:9px Arial;color:#788495;width:100%;text-align:center">Página <span class="pageNumber"></span> de <span class="totalPages"></span></div>',
                           margin={"top": "12mm", "right": "10mm", "bottom": "12mm", "left": "10mm"})
        finally:
            browser.close()
    if not pdf.startswith(b"%PDF-") or len(pdf) < 1000:
        raise ValueError("La captura de estados no produjo un PDF válido")
    return pdf


def attach_states_pdf(message, report, now, data_dir):
    """Un fallo del adjunto nunca impide el envío de la alerta de texto."""
    filename = f"Estados_operativos_Alto_Valle_{report['cutoff']}.pdf"
    body = message.get_content()
    try:
        pdf = render_states_pdf(report, now, data_dir)
        message.add_attachment(pdf, maintype="application", subtype="pdf", filename=filename)
        print(f"PDF de estados adjunto: {filename} ({len(pdf)} bytes)")
        return {"status": "attached", "filename": filename, "bytes": len(pdf)}
    except Exception as error:
        print(f"Aviso: falló el PDF de estados ({type(error).__name__}: {error}). La alerta se enviará igualmente.")
        message.clear_content()
        message.set_content(body + "\nNo se pudo generar el PDF de estados operativos en esta ejecución. Se envía igualmente la alerta.\n")
        return {"status": "failed", "error_type": type(error).__name__}


class GitHubState:
    def __init__(self, repository, token):
        import requests
        self.url = f"https://api.github.com/repos/{repository}/contents/{STATE_PATH}"
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        self.sha = None

    def load(self):
        import base64
        response = self.session.get(self.url, params={"ref": "main"}, timeout=30)
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        item = response.json()
        self.sha = item["sha"]
        state = json.loads(base64.b64decode(item["content"]))
        if not isinstance(state, dict):
            raise ValueError("Estado de alertas inválido")
        return state

    def save(self, state):
        import base64
        body = {"branch": "main", "message": "Registrar alerta de estados Alto Valle",
                "content": base64.b64encode((json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode()).decode()}
        if self.sha:
            body["sha"] = self.sha
        response = self.session.put(self.url, json=body, timeout=30)
        response.raise_for_status()
        self.sha = response.json()["content"]["sha"]


def deliver(report, now, state_store, send, *, data_dir=None):
    """Reserva el aviso antes de SMTP para no duplicar ante respuestas inciertas."""
    report = {**report, "alerts": [a for a in report["alerts"] if a["unit"] in UNITS]}
    if not report["alerts"]:
        return "sin_indisponibilidades"
    state = state_store.load()
    # Una alerta por fecha de ejecución y revisión operativa. Se repite al día siguiente.
    key = f"{now.date()}:{report['snapshot']}:{RECIPIENT}"
    previous = state.get("deliveries", {}).get(key)
    if previous:
        if previous["status"] == "sent":
            return "ya_enviado"
        raise RuntimeError("Hay un envío pendiente o incierto para esta revisión. Revisar el correo antes de reintentar; no se duplicó la alerta.")
    state.setdefault("deliveries", {})[key] = {"status": "pending", "reserved_at": now.isoformat(),
                                               "cutoff": report["cutoff"]}
    # Retener historial de 45 días; no eliminar avisos pendientes de revisión.
    oldest = (now.date() - timedelta(days=45)).isoformat()
    state["deliveries"] = {k: item for k, item in state["deliveries"].items()
                            if k[:10] >= oldest or item["status"] != "sent"}
    state_store.save(state)
    message = build_message(report, now)
    attachment = attach_states_pdf(message, report, now, data_dir or ROOT / "data")
    send(message)
    state["deliveries"][key].update({"status": "sent", "sent_at": now.isoformat(), "pdf": attachment})
    state_store.save(state)
    return "enviado"


def smtp_send(message):
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not password:
        raise RuntimeError("Falta GMAIL_APP_PASSWORD; no se envió la alerta")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=45) as smtp:
        smtp.login(SENDER, password)
        rejected = smtp.send_message(message, from_addr=SENDER, to_addrs=[RECIPIENT])
        if rejected:
            raise RuntimeError("SMTP no aceptó el destinatario de la alerta")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="Enviar por SMTP y registrar deduplicación en GitHub")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--pdf-output", type=Path, help="Guardar PDF para verificarlo sin enviar correo")
    args = parser.parse_args()
    if args.send and args.pdf_output:
        parser.error("--pdf-output es una verificación sin envío; no combinar con --send")
    now = datetime.now(ARG)
    report = analyze(args.data_dir, now.date())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.pdf_output:
        args.pdf_output.parent.mkdir(parents=True, exist_ok=True)
        args.pdf_output.write_bytes(render_states_pdf(report, now, args.data_dir))
        print(f"PDF generado: {args.pdf_output}")
    if not args.send:
        print("Simulación: no se envió ningún correo ni se modificó el estado.")
        return
    if report["warnings"] and not report["alerts"]:
        raise RuntimeError("Datos incompletos: no se pudo confirmar ausencia de indisponibilidades")
    if not report["alerts"]:
        print("Sin indisponibilidades en el último día informado; no se envía correo.")
        return
    token = os.environ.get("GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not all((token, repository, RECIPIENT, SENDER, os.environ.get("GMAIL_APP_PASSWORD"))):
        raise RuntimeError("Falta configurar GITHUB_TOKEN, GITHUB_REPOSITORY, AVAL_ALERT_TO, AVAL_ALERT_FROM o GMAIL_APP_PASSWORD; no se envió la alerta")
    result = deliver(report, now, GitHubState(repository, token), smtp_send, data_dir=args.data_dir)
    print(f"Resultado de alerta: {result}")


if __name__ == "__main__":
    main()
