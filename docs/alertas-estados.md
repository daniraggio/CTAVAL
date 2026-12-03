# Alertas de estados de Alto Valle

El workflow **Actualizar Planillas AVAL** ejecuta `scripts/alertas_estados.py --send` después de descargar y guardar correctamente las planillas en `main`. El script no utiliza ChatGPT ni capturas de pantalla.

- Destinatario exclusivo: variable de GitHub Actions **AVAL_ALERT_TO**.
- Remitente: variable **AVAL_ALERT_FROM**, con la cuenta SMTP ya utilizada por el workflow. Reutiliza `GMAIL_APP_PASSWORD` y usa `GITHUB_TOKEN` con permiso de escritura para el registro de envíos.
- Unidades: TG21, TG22, TG23, TV11 y TV12.
- Revisa las hojas `ESTADO_OPE` y `EST_REMUN`. Informa los códigos que empiezan por `i-`, incluyendo `i-i` e `i-s`. `lib`, ceros y celdas vacías no se consideran indisponibilidades.
- Analiza el último día efectivamente informado del mes actual. Durante los primeros cinco días del mes también consulta la planilla anterior. Las horas futuras se excluyen.
- Agrupa horas consecutivas de igual código y combina las fuentes cuando coinciden. Las columnas H1 a H24 se presentan como intervalos 00:00–01:00 a 23:00–24:00.
- Si no hay indisponibilidades no envía correo. Los datos incompletos se identifican; no se presentan como disponibilidad confirmada.
- Repite el aviso al día siguiente si el último parte aún registra indisponibilidades. Si no hay un parte más reciente, el correo indica explícitamente el corte y que no representa el estado en tiempo real. No reenvía todo el histórico del mes.
- Los reintentos del mismo día y revisión no duplican la alerta. Una revisión corregida puede generar un nuevo aviso ese día.

## Prueba sin enviar

```bash
pip install requests xlrd==2.0.1
python scripts/alertas_estados.py
```

Sin `--send` no consulta ni modifica el registro remoto y no usa SMTP.

## Configuración previa a habilitar

En Settings > Secrets and variables > Actions > Variables, configurar `AVAL_ALERT_TO` con el único destinatario acordado y `AVAL_ALERT_FROM` con la cuenta Gmail que corresponde a la contraseña ya guardada en `GMAIL_APP_PASSWORD`. Opcionalmente configurar `AVAL_DASHBOARD_URL` para incluir el enlace al tablero. No publicar direcciones ni credenciales en el código. Si falta una variable requerida, el script falla sin enviar.

## Registro y fallas

El registro `data/.operating_alerts_state.json` se crea en el primer envío. Se reserva el aviso antes de contactar SMTP y se confirma solo si el servidor acepta el mensaje. Si queda un estado `pending`, revisar el correo con el asunto, fecha y Message-ID antes de repetir: puede haberse enviado aunque la confirmación haya fallado. Tras verificar que no se envió, eliminar únicamente esa entrada para permitir un reintento.

Una falla de descarga o publicación impide el control y el correo de alerta. Si solo falla el nuevo control, el workflow queda fallido pero puede continuar el resumen por correo preexistente, siempre que las planillas se hayan publicado correctamente. El resumen conserva su script y sus destinatarios originales.

Este cambio no habilita el workflow pausado ni modifica su horario. Al habilitarlo, se conserva el cron existente `0 6 * * *` (03:00 de Argentina; GitHub puede demorar la ejecución).
