# Corrección de alertas de estados · Alto Valle

Cambios preparados para daniraggio/CTAVAL. Aún no aplicados: la conexión devuelve HTTP 403 y el inicio de sesión alternativo fue rechazado.

- Excluir permanentemente AVALTG21 del análisis, avisos y corte de datos.
- Adjuntar el PDF completo de Estado Operativo: TG23, TG22, TV11 y TV12.
- Generar el PDF con las planillas locales del mes de corte, sin autenticación del tablero ni dependencias de CDN.
- Continuar enviando la alerta de texto si falla la generación o incorporación del PDF, dejando aviso y diagnóstico.
- Verificar MIME, adjunto, exclusión de TG21 y continuidad de envío mediante pruebas sin SMTP real.

## Aplicación

Copiar los archivos conservando sus rutas al repositorio CTAVAL. Conservar los destinatarios y secretos ya configurados en GitHub Actions.
El flujo diario existente usa el script corregido y dispone de Chromium. Se agrega un flujo independiente de verificación que no envía correos y conserva el PDF de prueba como artefacto durante siete días.

## Validación

Pasaron 20 pruebas unitarias locales:

    python -m unittest discover -s tests -p test_alertas_estados.py -v

La captura PDF real requiere Chromium. No se pudo comprobar aquí por falta del navegador y bloqueo de su descarga; el flujo independiente verifica esa captura al publicar los cambios:

    python tests/render_states_pdf.py --output /tmp/Estados_operativos_Alto_Valle.pdf

La prueba comprueba todas las máquinas, el final de la grilla mensual, la ausencia de TG21 y el número de páginas. No envía correo.
