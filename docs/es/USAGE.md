# Referencia de uso de RepoBrain

La instalación, configuración del backend y plantillas de CLI locales (incluido Trae) están en [INSTALL.md](../../INSTALL.md). Esta página describe los comandos después de instalar.

## Contexto local y análisis opcional

En un repositorio, ejecuta `rb-refresh --facts` para analizar el código con
el modelo configurado. Las reglas de negocio reciben una segunda revisión.
Repite el comando para actualizar o reanudar. También puedes configurar
`RB_CONTEXT_FACTS=1`. Cambiar de modo puede exigir una reconstrucción.
Para un índice sin modelo usa solo `--scan-only`.

```bash
rb-refresh --project shop.json --facts
rb-context "¿Quién recibe el evento de reembolso?" --project shop.json --impact
```

Una pregunta posicional activa `context.v2` localmente. Las consultas con
opciones conservan `context.v1` salvo que indiques `--schema context.v2`.
En MCP usa `get_context` con `schema="context.v2"`. Consulta `coverage`,
`claims`, `checks`, `limitations` y las omisiones. Usa `--cursor` con el valor
de `continuations` y el mismo alcance para obtener más datos. Las explicaciones
del modelo requieren comprobación en el código.

`rb-ask "pregunta" --project shop.json --repo api --repo worker` envía
explícitamente la evidencia seleccionada al modelo del espacio de trabajo
que invoca el comando. El host se inicia en un directorio vacío. Usa comandos
de confianza disponibles en PATH o con ruta absoluta.
Consulta [la guía de proyectos](../en/AGENT_CONTEXT.md).

## Actualizar y preguntar

Ejecuta estos comandos en la raíz del proyecto:

```bash
rb-refresh
rb-ask "¿Cómo funciona la autenticación?"
```

`rb-refresh` elige automáticamente entre la primera construcción completa, una actualización incremental o la continuación de una tarea incompleta compatible con la versión actual. Si la base ya está actualizada, omite la generación. Después de un fallo, ejecuta el mismo comando de nuevo. Para iniciar explícitamente una reconstrucción completa:

```bash
rb-refresh --full
```

Para obtener documentos más breves, establece `RB_MODULE_DOC_TARGET_CHARS=8000` en el entorno o en el archivo `.env` del proyecto. Un valor positivo indica la extensión deseada en caracteres por grupo sin excluir archivos. Se conserva el texto completo aunque supere el objetivo. La actualización completa usa la primera línea de cada documento para crear el índice y omite la llamada adicional al modelo. Al cambiar el objetivo o las instrucciones de síntesis se necesita una generación compatible o una nueva compilación. Omite la opción o usa `0` para mantener el comportamiento original.

La actualización utiliza código confirmado en Git y exige un árbol de trabajo limpio. La primera construcción puede tardar varios minutos o más en repositorios grandes. Si falla, la base publicada anteriormente sigue disponible. `rb-ask` avisa cuando el conocimiento queda atrás del commit actual; preguntar nunca actualiza la base.

Para detectar cambios durante una respuesta, `rb-ask` lee dos veces el contenido completo de cada archivo normal sin seguimiento, antes y después de generar la respuesta. Calcula un hash en bloques de 64 KiB sin incluir el contenido en el mensaje al modelo ni en los registros. Los archivos grandes pueden ralentizar ambas comprobaciones. Para excluir datos locales o archivos de compilación, añade sus rutas a `.git/info/exclude` o `.gitignore`. Las comprobaciones omiten los archivos sin seguimiento que Git ignora y el directorio `.repobrain/`.

`--workspace` indica el directorio del proyecto y por defecto usa el directorio actual (`.`). Especifica una ruta si ejecutas desde otro lugar:

```bash
rb-refresh --workspace /path/to/project
rb-ask "¿Dónde están las pruebas?" --workspace /path/to/project
```

El paquete Engine proporciona `rb-refresh`, `rb-ask` y `rb-mcp`. El paquete CLI proporciona inyección de plantillas, diagnóstico y notas sin modelo. Con ambos paquetes instalados, `rb refresh` y `rb ask` delegan al mismo Engine y aceptan las opciones `--full`, `--json` y `--workspace` correspondientes a cada comando. Consulta [INSTALL.md](../../INSTALL.md).

## Llamadas desde scripts u otros agentes

Usa JSON cuando el consumidor pueda ejecutar comandos shell:

```bash
rb-ask "¿Cómo funciona la autenticación?" --workspace /path/to/project --json
```

Una llamada exitosa escribe este objeto en stdout y termina con código `0`:

```json
{
  "answer": "La autenticación está en src/auth.py …",
  "sources": ["src/auth.py:12"],
  "limitations": [],
  "workspace": "/path/to/project",
  "question": "¿Cómo funciona la autenticación?"
}
```

Si falla la ejecución de la consulta, stdout queda vacío, stderr recibe `{"error": "..."}` y el código de salida es `1`. El analizador rechaza argumentos inválidos con código `2`; una interrupción termina con código `130`. El comando equivalente es `rb ask "pregunta" --json`.

Cuando se pasa `--project`, el objeto JSON también incluye el campo `partial`:

| Código de salida | Campo `partial` | Significado |
| --- | --- | --- |
| `0` | omitido | Consulta normal (sin `--project`) completada. |
| `0` | `false` | Respuesta de proyecto completa. |
| `3` | `true` | Respuesta de proyecto parcial: aún se escribe JSON útil en stdout; conserva stdout y revisa `limitations`. |
| `1` | — | Fallo de ejecución: stdout vacío y stderr recibe `{"error": "..."}`. |
| `2` | — | Argumentos CLI inválidos rechazados por el analizador. |
| `130` | — | Interrupción del usuario. |

Los wrappers deben capturar stdout antes de evaluar el código de salida para no descartar resultados parciales en el código `3`:

```bash
set +e
out="$(rb-ask "¿Cómo funciona la autenticación?" --workspace /path/to/project --project shop.json --json)"
status=$?
set -e
if [ "$status" -eq 3 ]; then
  # Conserva el JSON completo en $out e inspecciona .limitations antes de confiar en él
  printf '%s\n' "$out" | jq -r '.limitations[]?' >&2
  printf '%s\n' "$out"
elif [ "$status" -ne 0 ]; then
  exit "$status"
else
  printf '%s\n' "$out"
fi
```

## Comandos slash del plugin

Estos comandos se ejecutan dentro del host con el plugin instalado; no son ejecutables shell:

| Propósito | Claude Code | Codex CLI |
|---|---|---|
| Configurar el backend | `/repobrain:rb-setup` | `/rb-setup` |
| Actualizar automáticamente | `/repobrain:rb-refresh` | `/rb-refresh` |
| Reconstruir por completo | `/repobrain:rb-refresh --full` | `/rb-refresh --full` |
| Consultar el proyecto | `/repobrain:rb-ask <pregunta>` | `/rb-ask <pregunta>` |
| Crear un repositorio desde la plantilla | `/repobrain:rb-init <nombre>` | `/rb-init <nombre>` |

Setup solo es necesario cuando el backend no está configurado. No existe un ejecutable shell independiente `rb-setup`; configura `.env` siguiendo [INSTALL.md](../../INSTALL.md) si usas el shell directamente.

## Archivos de instrucciones y notas opcionales

`rb init` inyecta instrucciones compartidas y archivos de arranque para IDEs en un directorio. Es opcional: la actualización crea su propio directorio de conocimiento sin este paso.

```bash
rb init /path/to/project
```

Por defecto, `rb init` conserva y omite los archivos existentes. Revisa los archivos generados antes de confirmarlos. `AGENTS.md` contiene las reglas compartidas y los archivos específicos de cada IDE remiten a ellas.

> **Advertencia:** `--force` sobrescribe los archivos de plantilla gestionados existentes en el directorio destino. Ejecútalo solo cuando quieras reemplazarlos intencionalmente:

```bash
rb init /path/to/project --force
```

El comando slash `rb-init` tiene otra función: invoca la skill `agent-repo-init` para crear un repositorio nuevo desde la plantilla de RepoBrain. No es un requisito para actualizar un proyecto existente. Consulta [Características Zero-Config](ZERO_CONFIG.md).

También puedes registrar hallazgos y decisiones sin llamar a un modelo:

```bash
rb report "El módulo de autenticación necesita refactoring"
rb log-decision "Usar PostgreSQL" "El equipo tiene experiencia operativa"
```

Los hallazgos se escriben en `.repobrain/memory/reports.md` y las decisiones en `.repobrain/decisions/log.md`. Ambos comandos aceptan `--workspace /path/to/project`.

> **Nota sobre la limpieza:** `rb clean` elimina el contenido de `.repobrain/memory/` (incluido `reports.md`), `artifacts/logs/` y el directorio heredado `memory/`, pero no elimina el historial de decisiones en `.repobrain/decisions/`. Sin `--force` pide confirmación antes de borrar; `--force` omite la pregunta. Revisa o guarda una copia de los archivos locales que quieras conservar antes de ejecutarlo.

## Diagnóstico

```bash
rb doctor --workspace /path/to/project
```

Doctor comprueba la instalación, la selección de backend y el conocimiento sin conexión. Usa `rb doctor --check-provider` para probar el backend de preguntas. La prueba de la API puede enviar la credencial configurada. Codex comprueba la sesión y los comandos genéricos no se ejecutan. Consulta [Troubleshooting](../en/TROUBLESHOOTING.md).

## Exponer RepoBrain como servidor MCP

Usa esta opción con clientes que consumen herramientas MCP. Construye la base y registra el servidor stdio, por ejemplo en Claude Code:

```bash
rb-refresh --workspace /path/to/project
claude mcp add repobrain rb-mcp -- --workspace /path/to/project
```

Otros clientes pueden usar el [ejemplo de configuración MCP](../examples/repobrain.mcp.json), cambiando la ruta del proyecto y asegurando que `rb-mcp` esté en su PATH. El servidor expone `ask_project(question)` y `refresh_project(full=False)`. Preguntar es de solo lectura; actualizar modifica el conocimiento y `full=True` inicia una reconstrucción completa.

Esta integración como servidor es distinta de RepoBrain consumiendo servidores MCP externos, como bases de datos o GitHub. Consulta [Integración MCP](MCP_INTEGRATION.md) para herramientas externas, [Sandbox](SANDBOX.md) para límites de ejecución y [Protocolo Swarm](SWARM_PROTOCOL.md) para el funcionamiento interno.
