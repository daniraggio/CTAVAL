"""Alertas después de descargar y publicar las planillas AVAL.

Sin --send solo analiza datos locales: no consulta GitHub ni envía correos.
El envío utiliza la cuenta SMTP ya configurada en update_aval.yml.
"""
from __future__ import annotations

import argparse
import hashlib
import io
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
UNITS = ("AVALTG21", "AVALTG22", "AVALTG23", "AVALTV11", "AVALTV12")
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


def read_sheet(sheet, datemode, year, month, today, normalize_states=True):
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
        hours = [(normalize(sheet.cell_value(r, c)) if normalize_states
                  else str(sheet.cell_value(r, c) or "").strip()) for c in range(2, 26)]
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


def state_capture_html(report, data_dir, source_path):
    """Reutiliza el CSS y el renderizador de Estado Operativo del tablero original.

    Solo carga las hojas locales del período del aviso. No consulta la web ni
    depende de la sesión del visitante o de la caché de GitHub Pages.
    """
    source = source_path.read_text(encoding="utf-8")
    css = re.search(r"<style[^>]*>(.*?)</style>", source, re.S)
    renderer = re.search(r"(const EST_LABELS\s*=.*?)(?=//[^\n]*INIT)", source, re.S)
    machines = re.search(r"const MKEYS\s*=\s*(\[[^;]+\]);", source)
    section = re.search(r'(<div class="sec" id="sec-estoperativo">.*?\n  </div>)', source, re.S)
    if not all((css, renderer, machines, section)) or "function buildEstOperativo" not in renderer.group(1):
        raise ValueError("Cambió la estructura del tablero; no se generó una captura incompleta")
    keys = json.loads(machines.group(1).replace("'", '"'))
    if not keys or any("AVAL" + key not in UNITS for key in keys):
        raise ValueError("Lista de unidades del tablero inesperada")
    cutoff = date.fromisoformat(report["cutoff"])
    book = xlrd.open_workbook(data_dir / f"AVAL_{cutoff.year}_{cutoff.month:02d}.xls")
    data = {}
    try:
        for unit in keys:
            name = f"AVAL{unit}-EST_REMUN"
            rows = read_sheet(book.sheet_by_name(name), book.datemode, cutoff.year, cutoff.month,
                              cutoff + timedelta(days=1), normalize_states=False)
            data[unit] = [{"fecha": day.isoformat(), "h": values} for day, values in sorted(rows.items())]
    finally:
        book.release_resources()
    state_section = section.group(1).replace('class="sec"', 'class="sec active"', 1)
    # Los datos provienen del XLS, no de texto HTML de la fuente externa.
    encoded = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    script = (f"const MKEYS={json.dumps(keys)}; const MONTH='{cutoff:%Y_%m}';"
              f"const CAPTURE_DATA={encoded};"
              "const ESTKEYS=Object.fromEntries(MKEYS.map(m=>[m,m]));"
              "const getRows=k=>CAPTURE_DATA[k]||[];"
              "const fmtDate=d=>d.slice(8)+'-'+d.slice(5,7);"
              + renderer.group(1) + "\nbuildEstOperativo();")
    return ("<!doctype html><html lang='es'><head><meta charset='utf-8'><style>"
            + css.group(1) + "</style></head><body><main style='padding:24px;width:1240px' id='capture'>"
            "<div class='hdr'><div><div class='page-title'>Central Térmica Alto Valle</div>"
            "<div class='page-sub'>Estado Operativo</div></div>"
            f"<span class='badge'>Mes {cutoff:%m/%Y} - datos hasta {cutoff:%d/%m/%Y}</span></div>"
            + state_section + "</main><script>" + script + "</script></body></html>")


def render_state_pdf(report, data_dir, source_path):
    """Captura real del componente del tablero, paginada en A3 horizontal."""
    from PIL import Image
    from playwright.sync_api import sync_playwright
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    document = state_capture_html(report, data_dir, source_path)
    with sync_playwright() as playwright:
        options = {"headless": True}
        if os.environ.get("CHROMIUM_EXECUTABLE"):
            options["executable_path"] = os.environ["CHROMIUM_EXECUTABLE"]
        browser = playwright.chromium.launch(**options)
        try:
            page = browser.new_page(viewport={"width": 1240, "height": 1000}, device_scale_factor=2)
            page.route("**/*", lambda route: route.abort())
            page.set_content(document, wait_until="load")
            page.locator("#estop-content table").first.wait_for(state="visible", timeout=15000)
            if page.locator("#estop-content tbody tr").count() < 24:
                raise ValueError("El tablero no renderizó el detalle horario esperado")
            capture = page.locator("#capture")
            bounds = capture.bounding_box()
            # Puntos de corte al final de filas/tablas para evitar partir texto.
            breaks = page.evaluate("""() => {
                const top=document.querySelector('#capture').getBoundingClientRect().top;
                return [...document.querySelectorAll('#estop-content tr, #estop-content > div')]
                  .map(el=>el.getBoundingClientRect().bottom-top).sort((a,b)=>a-b);
            }""")
            screenshot = capture.screenshot(type="png", animations="disabled", timeout=30000)
        finally:
            browser.close()
    image = Image.open(io.BytesIO(screenshot)).convert("RGB")
    width, height = landscape(A3)
    margin, header = 24, 30
    scale = (width - 2 * margin) / image.width
    max_slice = int((height - 2 * margin - header) / scale)
    ratio = image.height / bounds["height"]
    safe = sorted({int(point * ratio) for point in breaks if point > 0})
    slices, start = [], 0
    while start < image.height:
        end = min(start + max_slice, image.height)
        if end < image.height:
            candidates = [point for point in safe if start + max_slice * .45 < point <= end]
            if candidates:
                end = max(candidates)
        slices.append((start, end))
        start = end
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(width, height))
    pdf.setTitle("Alto Valle - Estado Operativo - " + report["cutoff"])
    for number, (start, end) in enumerate(slices, 1):
        pdf.setFillColorRGB(.05, .06, .08)
        pdf.rect(0, 0, width, height, stroke=0, fill=1)
        pdf.setFillColorRGB(.91, .92, .95)
        pdf.setFont("Helvetica", 10)
        pdf.drawString(margin, height - 19, "Estado Operativo - datos hasta " + report["cutoff"])
        pdf.drawRightString(width - margin, 10, f"{number} / {len(slices)}")
        crop = image.crop((0, start, image.width, end))
        rendered_height = crop.height * scale
        pdf.drawImage(ImageReader(crop), margin, height - margin - header - rendered_height,
                      width=width - 2 * margin, height=rendered_height)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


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


def deliver(report, now, state_store, send, attachment_factory=None):
    """Reserva el aviso antes de SMTP para no duplicar ante respuestas inciertas."""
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
    message = build_message(report, now)
    if attachment_factory:
        try:
            content = attachment_factory()
            if not content.startswith(b"%PDF-"):
                raise ValueError("No se generó un PDF válido")
            message.add_attachment(content, maintype="application", subtype="pdf",
                                   filename=f"Alto_Valle_Estado_Operativo_{report['cutoff']}.pdf")
            body = message.get_body(preferencelist=("plain",))
            body.set_content(body.get_content() + "\nSe adjunta la captura completa de Estado Operativo del mes indicado. "
                             "El PDF reproduce las unidades que muestra esa vista del tablero; el texto de alerta revisa las cinco unidades.\n")
        except Exception as error:
            # El PDF es complementario: su falla nunca debe bloquear la alerta.
            print(f"Aviso: no se pudo adjuntar el PDF ({type(error).__name__}). Se enviará la alerta igualmente.")
            # Reconstruir el mensaje garantiza que no quede un adjunto parcial.
            message = build_message(report, now)
            message.set_content(message.get_content() + "\nNo se pudo generar o adjuntar el PDF de Estado Operativo en esta ejecución. "
                                "La alerta se envía igualmente, sin el adjunto.\n")
    state.setdefault("deliveries", {})[key] = {"status": "pending", "reserved_at": now.isoformat(),
                                               "cutoff": report["cutoff"]}
    # Retener historial de 45 días; no eliminar avisos pendientes de revisión.
    oldest = (now.date() - timedelta(days=45)).isoformat()
    state["deliveries"] = {k: item for k, item in state["deliveries"].items()
                            if k[:10] >= oldest or item["status"] != "sent"}
    state_store.save(state)
    send(message)
    state["deliveries"][key].update({"status": "sent", "sent_at": now.isoformat()})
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
    parser.add_argument("--pdf-preview", type=Path, help="Guardar PDF local sin enviar correos ni registrar envíos")
    args = parser.parse_args()
    now = datetime.now(ARG)
    report = analyze(args.data_dir, now.date())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.pdf_preview:
        args.pdf_preview.parent.mkdir(parents=True, exist_ok=True)
        args.pdf_preview.write_bytes(render_state_pdf(report, args.data_dir, ROOT / "index.html"))
        print("PDF de prueba generado; no se envió correo ni se modificó el estado.")
        return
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
    result = deliver(report, now, GitHubState(repository, token), smtp_send,
                     attachment_factory=lambda: render_state_pdf(report, args.data_dir, ROOT / "index.html"))
    print(f"Resultado de alerta: {result}")


if __name__ == "__main__":
    main()

