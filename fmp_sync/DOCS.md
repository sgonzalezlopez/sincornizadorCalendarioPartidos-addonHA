# FMP Hockey Sync — Home Assistant OS

Versión 0.1.1. Empaquetado independiente para Home Assistant OS.

Empaqueta el panel Flask, SQLite, Google Calendar, Telegram, MQTT y el diagnóstico anterior. Añade una prueba de Chromium en Ingress. **La fuente basada en navegador aún no se ha integrado en el motor de sincronización:** no tiene IDs estables verificados. El modo predeterminado `probe` no inicia el planificador, MQTT ni envía avisos o escribe en Google Calendar. El modo `legacy` conserva la fuente original (actualmente falla con HTTP 410); no activarlo mientras no se valide.

## Instalar localmente (repositorio privado)

1. Clona el repositorio en un equipo donde ya tengas acceso a GitHub.
2. Usa el recurso Samba `addons` de HAOS o el acceso a la carpeta local de aplicaciones que ya tengas configurado. Copia la carpeta completa `fmp_sync` dentro de `addons`. No copies credenciales a esta carpeta.
3. En HAOS ve a Ajustes → Apps (Complementos) → tienda de apps y recarga el catálogo local. Instala FMP Hockey Sync. La compilación descarga dependencias y Chromium, y puede tardar varios minutos.
4. Mantén `mode: probe`, `import_on_start: false`. Inicia la app y abre su panel. Añade tus equipos e IDs de liga en Configuración (o importa tu base de datos), ejecuta «Prueba Chromium» y contrasta los candidatos con el portal. Una instalación nueva no tiene equipos predeterminados. Todos los datos de equipos residen en SQLite local persistente.
5. Si Chromium no arranca con su sandbox, revisa el log y no desactives la protección de Home Assistant.

No se necesita publicar este repo privado ni abrir puertos. No se ha compilado ni instalado todavía en el equipo HAOS.

## Migración de datos (antes del primer arranque si quieres conservar el historial)

En la Pi antigua, genera una copia consistente de SQLite con Python (no copiar un DB en uso sin su WAL):

```bash
cd /ruta/al/sincronizador-anterior
mkdir -p ~/fmp-sync-export
chmod 700 ~/fmp-sync-export
python3 - <<'PY'
import os, sqlite3
from pathlib import Path
out=Path.home()/"fmp-sync-export"/"fmp-sync.db"
os.umask(0o077)
with sqlite3.connect("fmp-sync.db") as src, sqlite3.connect(out) as dst:
    src.backup(dst)
PY
cp service_account.json ~/fmp-sync-export/
chmod 600 ~/fmp-sync-export/*
```

Transfiere **solo localmente** ambos ficheros a `share/fmp-sync-import` de HAOS, con acceso restringido. No subirlos a GitHub. Configura `import_on_start: true` **antes del primer arranque**, manteniendo `mode: probe`. Después del mensaje de importación, desactiva `import_on_start` antes de reiniciar y retira la copia temporal de `share` cuando compruebes los datos. El importador no sobrescribe los datos de una instancia iniciada anteriormente. Se conserva el fichero original en la Pi antigua.

No activar el modo legacy ni apagar el sincronizador antiguo hasta comparar las fuentes y contar con una versión que preserve IDs y eventos ante una respuesta parcial. No ejecutar dos sincronizadores con escritura habilitada simultáneamente.

## Pruebas sin servicios externos

```bash
cd fmp_sync/app
python tests/test_core.py
python tests/test_mqtt.py
python tests/test_browser_probe.py
```
