# ⚡ Características Zero-Config

## 🎯 La Filosofía Zero-Config

**Detén la escritura de boilerplate.** El RepoBrain Workspace automáticamente descubre y carga tus herramientas y contexto sin configuración manual.

## 🛠️ Descubrimiento Automático de Herramientas

Coloca cualquier archivo Python en `engine/repobrain_engine/tools/` y el agente lo usará inmediatamente—sin imports, sin registro, sin boilerplate.

### Cómo Funciona

1. **Define tu Herramienta**:
```python
# engine/repobrain_engine/tools/sentiment_analyzer.py
def analyze_sentiment(text: str) -> dict:
    """Analiza el sentimiento del texto dado.
    
    Args:
        text: El texto a analizar
        
    Returns:
        Un diccionario con puntuación de sentimiento y etiqueta
    """
    if len(text) > 10:
        return {"score": 0.8, "label": "positivo"}
    return {"score": 0.3, "label": "neutral"}
```

2. **Refresca el Knowledge Hub** (una sola vez):
```bash
rb-refresh --workspace .
```

3. **Úsala Inmediatamente** en prompts:
```
"Analiza el sentimiento de estas reseñas de clientes..."
```

El agente descubrirá y usará automáticamente `analyze_sentiment()`.

## 🎓 Descubrimiento Automático de Skills

Coloca una carpeta de skill en `engine/repobrain_engine/skills/` (con `SKILL.md` y opcionalmente `tools.py`) y el agente cargará automáticamente:
- Documentación de `SKILL.md` en el contexto del prompt
- Funciones públicas de `tools.py` como herramientas invocables

### Ejemplo integrado: `agent-repo-init`

Este repositorio incluye:
- `engine/repobrain_engine/skills/agent-repo-init/`: integración de skill dentro del agente (`init_agent_repo`)
- `skills/agent-repo-init/`: paquete de skill portable con script de ejecución

`agent-repo-init` soporta:
- `quick`: scaffold limpio
- `full`: scaffold + perfil de runtime (`.env`, mission, perfil de contexto e informe)

Úsalo para crear una copia limpia del proyecto base sin heredar estado local de runtime (por ejemplo `.git`, cachés, entornos virtuales locales y archivos de memoria en ejecución).

## 📚 Selección de contexto para preguntas

El flujo de preguntas de RepoBrain selecciona fuentes compatibles; no inyecta automáticamente todos los archivos `.context/*.md` en cada prompt. Puede incluir conocimiento publicado, como estructura y convenciones, `CONTEXT.md` y `AGENTS.md` en la raíz del workspace y entradas de memoria. La selección depende de la disponibilidad, la pregunta y un presupuesto de caracteres; un archivo puede omitirse si se agota el presupuesto.

Por ejemplo, añade instrucciones en la raíz del workspace:

```bash
if [ ! -e CONTEXT.md ] && [ ! -L CONTEXT.md ]; then
  (set -C; cat > CONTEXT.md <<'EOF'
# Project guidance
Use Google-style docstrings.
EOF
  )
fi
rb-ask --workspace . "Where is the API implemented?"
```

El constructor de contexto puede seleccionar este archivo si cabe en el presupuesto. Los perfiles de contexto del host o runtime creados por el scaffolding son distintos de las fuentes seleccionadas por el flujo de preguntas; crear un perfil no incorpora automáticamente archivos Markdown arbitrarios.

---

**Siguiente:** [Hoja de Ruta de Desarrollo](ROADMAP.md) | [Índice Completo](README.md)
