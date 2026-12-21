## 0.1.3

- Diagnóstico de recursos bloqueados por ORB: vuelve a pedirlos y registra código HTTP, Content-Type, tamaño, redirección e inicio del cuerpo (sin cambiar la navegación).
- Con `debug` registra el Content-Type de scripts y CSS de SIDGAD.

## 0.1.2

- Trazas de depuración de la prueba Chromium en el Registro del complemento: tiempos de arranque y carga, respuestas HTTP con error, peticiones fallidas, errores de consola/JS y bloqueos.
- Al fallar una liga guarda captura de pantalla y texto visible en `/data/probe-debug` (visibles desde el panel).
- Nuevas opciones `debug` (trazas detalladas) y `probe_timeout` (10–120 s, por defecto 60).
- Log de la prueba ampliado a 20.000 caracteres.

## 0.1.1

- Elimina valores de equipos y ligas predeterminados; configuración exclusivamente local.
- Añade equipos manualmente y prueba ligas configuradas en SQLite.
- Datos de pruebas ficticios.

## 0.1.0

- Primera estructura HAOS para aarch64/amd64 e Ingress.
- Modo probe sin sincronización ni avisos automáticos.
- Copia de código actual y diagnóstico Chromium, aún no validado en HAOS.
- Importación optativa de datos persistentes.
