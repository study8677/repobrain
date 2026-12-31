# 🔥 Modelo de Colaboración Multi-Agente

## 🪐 Descripción General de la Arquitectura

RepoBrain utiliza dos Swarms de Agentes especializados para impulsar su funcionalidad central:

1. **Refresh Swarm** — Escanea el proyecto y genera artefactos de conocimiento
2. **Ask Swarm** — Responde preguntas sobre el codebase usando la base de conocimiento generada

Estos swarms están definidos en `engine/repobrain_engine/hub/agents.py` e impulsados por `refresh_pipeline.py` y `ask_pipeline.py`.

## 🔄 Refresh Swarm: Cadena de Análisis en Tres Etapas

Cuando ejecutas `rb-refresh`, el Refresh Swarm analiza tu codebase y genera un documento de convenciones del proyecto.

### Arquitectura: Cadena de Handoff de Tres Agentes

```mermaid
graph LR
    Scan[Reporte de Escaneo] --> SA[ScanAnalyst]
    SA --> AR[ArchitectureReviewer]
    AR --> CW[ConventionWriter]
    CW --> Doc[conventions.md]
```

### Los Tres Roles de Agentes

#### 🔍 ScanAnalyst
**Responsabilidad:** Especialista en análisis de código enfocado en detección de lenguajes y frameworks

**Analiza:**
- Lenguajes de programación y su distribución (primarios vs secundarios)
- Frameworks y bibliotecas detectados (web, datos, ML, etc.)
- Observaciones de patrones y estilos de código (nomenclatura, estructura, idiomas)
- Enfoque de gestión de dependencias

Pasa el control a ArchitectureReviewer al completar.

#### 🏗️ ArchitectureReviewer
**Responsabilidad:** Revisor de arquitectura de software

**Analiza:**
- Estructura de directorios del proyecto y patrones de organización
- Enfoque de pruebas, framework e indicadores de cobertura
- Configuración de pipeline CI/CD y automatización
- Configuración de Docker/contenedores
- Sistema de construcción y enfoque de empaquetado
- Patrones de gestión de configuración

Se basa en el análisis del agente anterior y añade hallazgos estructurales, luego pasa el control a ConventionWriter.

#### ✍️ ConventionWriter
**Responsabilidad:** Especialista en redacción de documentación técnica

**Produce:**
Usando TODO el análisis de los agentes anteriores, produce un documento de convenciones conciso (formato Markdown) que cubre:
- Lenguaje(s) y framework(s) principales
- Descripción general de la estructura del proyecto
- Observaciones de estilo de código
- Enfoque de pruebas
- Configuración CI/CD

Lo mantiene bajo 300 palabras, genera SOLO contenido Markdown.

### Ubicación de Implementación

- **Código:** `build_refresh_swarm()` en `engine/repobrain_engine/hub/agents.py`
- **Pipeline:** `engine/repobrain_engine/hub/refresh_pipeline.py`
- **Almacenamiento:** Conocimiento generado guardado en directorio `.repobrain/` (en proyecto objetivo, no en este repo)

### Modo Host-Runner

Cuando no hay API key configurada (`RB_HOST_RUNNER` establecido en `codex` o `generic`), Refresh usa un Agente de Convenciones de turno único sin herramientas (`build_single_turn_convention_agent()`) que colapsa la cadena de tres etapas en una sola generación.

**Importante:** El modo host-runner para refresh es de turno único solamente. No usa la cadena completa de handoff de tres agentes.

## Respuestas anteriores de un solo repositorio

Cuando ejecutas `rb-ask "pregunta"`, el Ask Swarm enruta tu pregunta al agente del módulo relevante y devuelve una respuesta con rutas de archivo y números de línea.

### Arquitectura: Patrón Router-Worker

```mermaid
graph TD
    User[Pregunta del Usuario] --> Router[Router Agent]
    Router --> MA1[ModuleAgent: auth]
    Router --> MA2[ModuleAgent: api]
    Router --> MA3[ModuleAgent: database]
    Router --> Git[GitAgent: historial git]
    MA1 --> Router
    MA2 --> Router
    MA3 --> Router
    Git --> Router
    Router --> Answer[Respuesta Final + Citas]
```

### Roles de Agentes

#### 🧭 Router Agent
**Responsabilidad:** Enrutamiento de preguntas y síntesis de respuestas

**Flujo de Trabajo:**
1. Lee la pregunta del usuario
2. Identifica módulo(s) relevante(s) basado en el mapa de estructura del proyecto
3. Pasa el control al ModuleAgent apropiado
4. Para preguntas relacionadas con git (cambios recientes, historial de commits), pasa el control a GitAgent
5. Para preguntas entre módulos, pasa el control a un módulo primero; ese módulo puede pasar el control a otros según sea necesario
6. Sintetiza los hallazgos de los agentes en una respuesta final

**Requisitos de Respuesta:**
- Comenzar con una respuesta directa a la pregunta
- **Citar rutas de archivo específicas, números de línea y nombres de funciones**
- Incluir historial de commits cuando explique el "por qué"
- Ser conciso (bajo 200 palabras a menos que la pregunta demande más)

#### 📦 ModuleAgent (Creado Dinámicamente)
**Responsabilidad:** Conocimiento profundo de un módulo específico

Cada módulo obtiene su propio agente con:
- Conocimiento del agente del módulo (`agents/*.md` — resúmenes de módulos agrupados o `modules/*.md` heredado)
- Herramientas para explorar código (read_file, search_code, etc.)
- Capacidad de pasar el control a otros ModuleAgents para información entre módulos

El flujo anterior crea un ModuleAgent por módulo. Las generaciones anteriores usan el mapa para elegir documentos.

#### 📜 GitAgent
**Responsabilidad:** Historial de Git y análisis de cambios

Maneja preguntas sobre:
- Commits recientes y cambios
- Quién cambió qué
- Historial de cambios y justificación
- Información de blame

### Ubicación de Implementación

- **Código:** Lógica de construcción de Router y ModuleAgent en `engine/repobrain_engine/hub/agents.py`
- **Pipeline:** `engine/repobrain_engine/hub/ask_pipeline.py`
- **Conocimiento:** Lee del directorio de generación apuntado por `.repobrain/current.json`

### Evidencia y selección de documentos

Cuando hay un índice de afirmaciones publicado, el host y la API utilizan
la misma evidencia `context.v2`. Los datos obsoletos o ausentes se indican
explícitamente. Una consulta de proyecto envía solo la evidencia seleccionada
al modelo del espacio de trabajo que la inicia.

Las generaciones anteriores conservan la ruta del inventario de documentos
y el mapa de módulos. Se informa de documentos ilegibles o recortados. Si
no hay un documento relevante, se puede revisar el proyecto directamente.
Los errores del modelo se comunican al usuario.

Para preguntas entre módulos en la ruta `map.md` / `agents/*.md`, los Reader
Agents trabajan en paralelo y un Synthesizer combina sus hallazgos. Si un lector
falla tras los reintentos o devuelve una salida vacía, se conservan los resultados
útiles y un aviso **Partial answer** identifica los módulos sin respuesta.
La respuesta explícita `(not relevant)` no cuenta como un fallo. Si la síntesis
falla o devuelve una salida vacía, se devuelven todas las respuestas útiles en
orden de enrutamiento y documento, con sus módulos y referencias originales,
indicando que los hallazgos no se han conciliado. Este fallback no realiza otra
llamada al modelo. Si fallan todos los lectores, se devuelve un error. Si todos indican que el contenido no es pertinente, se puede revisar el código.

## 🔧 Configuración y Extensión

### Usando Diferentes Backends LLM

1. **Basado en API (estándar):**
   ```bash
   rb-setup  # Elige OpenAI, DeepSeek, Groq, etc.
   ```

2. **Host-runner (sin API key):**
   ```bash
   # Preset Codex (configuración incorporada)
   export RB_HOST_RUNNER=codex
   
   # Generic runner (requiere plantilla RB_HOST_COMMAND)
   export RB_HOST_RUNNER=generic
   export RB_HOST_COMMAND='trae-cli exec --cd {workspace} --sandbox read-only --skip-git-repo-check --ephemeral -o {output_file}'
   export RB_HOST_OUTPUT_MODE=file
   # Usa IDE CLI con sesión iniciada, no se necesita API key
   ```

3. **Endpoint personalizado compatible con OpenAI:**
   ```bash
   export OPENAI_BASE_URL=https://tu-endpoint.com/v1
   export OPENAI_API_KEY=tu-key
   export OPENAI_MODEL=tu-modelo
   ```

### Actualización Automática

Para árboles de trabajo limpios con cambios confirmados:

```bash
rb-refresh
```

Usa el mismo comando para la primera construcción, nuevos commits y una tarea
interrumpida. RepoBrain construye, reanuda una tarea coincidente, actualiza los
grupos afectados o termina si la base ya está actualizada. `rb-refresh --full`
inicia una reconstrucción completa nueva. `--workspace` usa el directorio actual
por defecto; se requiere un árbol Git limpio.

En una actualización incremental:
- **ImpactPlanner** analiza git diff para determinar módulos afectados
- **ImpactVerifier** verifica el análisis de impacto
- Solo se actualizan los agent-groups afectados
- Acelera significativamente la iteración en codebases grandes

Implementación: `engine/repobrain_engine/hub/incremental.py`

## 📊 Ejemplos de Flujo de Trabajo

### Ejemplo 1: Inicializar Nuevo Proyecto

```bash
# 1. Configurar backend
rb-setup

# 2. Escanear proyecto y construir base de conocimiento
rb-refresh

# 3. Verificar base de conocimiento
rb report  # Muestra módulos detectados, lenguajes, etc.

# 4. Comenzar a hacer preguntas
rb-ask "¿Cómo funciona la autenticación?"
```

### Ejemplo 2: Actualizaciones Incrementales

```bash
# Hacer algunos cambios y confirmar
git add .
git commit -m "Actualizar lógica de auth"

# Actualización incremental rápida (solo módulos afectados)
rb-refresh

# Verificar actualizaciones
rb-ask "¿Qué cambió en el módulo auth?"
```

### Ejemplo 3: Uso de Depuración

```bash
# Preguntar con salida verbosa (progreso en streaming)
rb-ask "¿Dónde está la conexión de base de datos?"

# Verificar estado de actualización
rb report

# Forzar actualización completa (no incremental)
rb-refresh --full
```

## 🐛 Solución de Problemas

### Falla la Inicialización del Agente

```bash
# Verificar si el SDK del Agente está instalado
pip show openai-agents

# Verificar configuración LLM
cat .env | grep OPENAI
```

### Base de Conocimiento Incompleta

```bash
# Verificar estado de actualización
rb report

# Forzar actualización completa (no incremental)
rb-refresh --full

# Verificar logs de generación
ls -la .repobrain/
cat .repobrain/current.json
```

### Ask Devuelve "No Encontrado"

Posibles causas:
1. Base de conocimiento no generada o obsoleta → Ejecutar `rb-refresh`
2. Módulo no detectado por el escáner → Verificar salida de `rb report`
3. Pregunta enrutada al módulo incorrecto → Probar pregunta más específica

## 🔗 Integración MCP

RepoBrain expone su funcionalidad central como herramientas MCP vía `rb-mcp`:

- **`ask_project`** — Responder preguntas del codebase
- **`refresh_project`** — Actualizar base de conocimiento

Implementación del servidor MCP: `engine/repobrain_engine/hub/mcp_server.py`

## 🚀 Consejos de Rendimiento

### Acelerar Actualización
- Ejecutar `rb-refresh` después de commits; selecciona actualización incremental automáticamente
- Las exclusiones de escaneo están incorporadas (venv, node_modules, .git, etc. — ver `SKIP_DIRS` en `engine/repobrain_engine/hub/_constants.py`)
- Para acelerar la actualización con OpenAI, prueba `gpt-6-luna` con `RB_REASONING_EFFORT=low`.

### Mejorar Calidad de Respuesta
- Mantener base de conocimiento actualizada (ejecutar `rb-refresh` regularmente)
- Hacer preguntas específicas (mencionar nombres de archivos, características o módulos)
- Usar modelos de mayor capacidad para consultas complejas

## 📚 Referencias

### Archivos Principales
- `engine/repobrain_engine/hub/agents.py` — Definiciones de agentes
- `engine/repobrain_engine/hub/refresh_pipeline.py` — Flujo de actualización
- `engine/repobrain_engine/hub/ask_pipeline.py` — Flujo de preguntas
- `engine/repobrain_engine/hub/incremental.py` — Actualización incremental
- `engine/repobrain_engine/hub/host_runner.py` — Backend CLI local
- `engine/repobrain_engine/hub/storage.py` — Almacenamiento de conocimiento

### Documentación Relacionada
- [Filosofía del Proyecto](PHILOSOPHY.md) — Límites del producto y alcance de soporte
- [Características Zero-Config](ZERO_CONFIG.md) — Descubrimiento de herramientas y contexto
- [Inicio Rápido](QUICK_START.md) — Instalación y primeros pasos

---

**Siguiente:** [Características Zero-Config](ZERO_CONFIG.md) | [Índice Completo](README.md)
