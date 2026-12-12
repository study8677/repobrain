<div align="center">

<img src="docs/assets/logo.svg" width="76" alt="RepoBrain"/>

# RepoBrain

**Rastrea el impacto de un cambio en varios repositorios Git con una sola consulta local.**

Codex y Claude Code pueden localizar quién llama a una API, dónde se procesa la solicitud y qué servicios reciben el evento, con archivos y líneas de código.

[Inicio rápido](#inicio-rápido) · [Guía multirrepositorio en inglés](docs/en/AGENT_CONTEXT.md) · [English](README.md) · [中文](README_CN.md)

</div>

<img src="docs/assets/impact.svg" alt="Un cambio en issue_refund puede afectar al cliente web y al suscriptor de refund.approved.v2." width="980"/>

Dos servicios definen `credit()`, pero solo uno se suscribe a `refund.approved.v2`. Este [ejemplo con cuatro repositorios](docs/examples/refund_demo.py) muestra cómo localizar el archivo que conviene revisar antes de modificar la API.

## Inicio rápido

Necesitas Python 3.10+, Git y [pipx](https://pipx.pypa.io/). **La consulta funciona sin clave de API, indexación previa ni servidor MCP.**

```bash
git clone https://github.com/study8677/repobrain.git
cd repobrain
pipx install ./engine
python docs/examples/refund_demo.py
```

El ejemplo crea cuatro repositorios temporales, ejecuta `rb-context --impact` y resume el JSON devuelto. Tus proyectos quedan intactos.

<details>
<summary>Ver la grabación en la terminal</summary>

<img src="docs/assets/demo.gif" width="900" alt="Análisis local del impacto de un cambio en el proceso de reembolso"/>

</details>

### Prueba con tu código

Sustituye las rutas y el símbolo por los de tu proyecto. Si trabajas en un solo repositorio, ejecuta `rb-context --anchor miFuncion` desde su directorio.

```bash
rb-context --workspace ./web --workspace ./api --workspace ./worker \
  --anchor issue_refund --impact
```

El agente recibe relaciones posibles y referencias al código. Puede ampliar varios fragmentos en la siguiente consulta. Si sueles trabajar con los mismos repositorios, [guarda un manifiesto](docs/en/AGENT_CONTEXT.md).

## Qué puede comprobar el agente

- **¿Quién llama a este servicio?** Busca por método y ruta HTTP o por servicio y método gRPC.
- **¿Qué servicios consumen el evento?** Busca suscriptores por tema y versión. Comprueba la configuración y los registros para confirmar la entrega.
- **¿Coincide el resultado con mi rama?** Revisa el commit, la versión del índice y los cambios locales de cada repositorio. Si falta uno, el resultado conserva las demás pruebas e indica `partial: true`.

## Compatibilidad

| Entorno | Integración |
|---|---|
| Claude Code, Codex CLI | [Instala el complemento](INSTALL.md) para que el agente descubra la habilidad [rb-context](skills/rb-context/SKILL.md). |
| Cursor, Windsurf, Gemini CLI, VS Code + Copilot, Cline, Aider, DeepSeek Harness | Usa la CLI, instrucciones locales opcionales o MCP según el entorno. |
| Scripts y otros agentes | Lee el JSON de `rb-context`. Para clientes que solo admiten MCP, usa `get_context` con un servidor `rb-mcp --project shop.json`. |

## Evaluación

La [prueba de septiembre de 2026](benchmarks/codegraph-comparison/results/latest-v2-full-report.md) comparó 60 consultas por herramienta en Flask, ripgrep, Vite y Prometheus. Se evaluó el flujo de preguntas con un modelo. El nuevo comando local `rb-context` quedó fuera de la prueba.

| Métrica | RepoBrain | CodeGraph + Trae |
|---|---:|---:|
| Exactitud semántica ponderada en evaluación ciega | **95,83 %** | 84,17 % |
| Consultas completadas | **60/60** | 53/60 |
| Cobertura de referencias esperadas | 75,0 % | **79,8 %** |
| Tiempo de construcción inicial | 7.420,63 s | **9,58 s** |

RepoBrain generó documentos de conocimiento durante la construcción inicial. CodeGraph creó un grafo estático y fue la única herramienta que produjo resultados utilizables en la prueba de estrés con Grafana.

## Cómo funciona

`rb-context` consulta archivos actuales e índices locales sin invocar otro modelo. Cada repositorio conserva su historial Git y su base de conocimiento opcional en `.repobrain/`. La consulta sigue hasta dos saltos entre contratos estáticos. Las rutas dinámicas y los adaptadores propios pueden requerir una revisión manual.

- **Índice local**. Ejecuta `rb-refresh --scan-only` con el árbol de trabajo limpio. Consulta las versiones con `rb-refresh --project shop.json --status`.
- **Respuestas generadas**. [Configura un modelo](INSTALL.md), ejecuta `rb-refresh` y pregunta con `rb-ask "¿Cómo funciona la autenticación?"`.
- **Instalación asistida**. Comparte [AI_INSTALL.md](AI_INSTALL.md) con tu agente. Puedes omitir `rb init` en proyectos existentes.

[Arquitectura](docs/es/SWARM_PROTOCOL.md) · [Filosofía](docs/es/PHILOSOPHY.md) · [Primeros pasos](docs/es/QUICK_START.md)

## Documentación

- [Instalación y resolución de problemas](INSTALL.md)
- [Comandos, JSON e integraciones opcionales](docs/es/USAGE.md)
- [Arquitectura de conocimiento y preguntas](docs/es/SWARM_PROTOCOL.md)
- [Herramientas MCP externas](docs/es/MCP_INTEGRATION.md) · [Configuración del sandbox](docs/es/SANDBOX.md)
- [Cambios de versión](CHANGELOG.md)
- Documentación completa: [Español](docs/es/README.md) · [English](docs/en/README.md) · [中文](docs/zh/README.md)

**Feedback de auditoría NLPM** — Este repositorio se ha beneficiado de [NLPM](https://github.com/xiaolai/nlpm-for-claude), un linter de programación en lenguaje natural para plugins de Claude Code, skills y definiciones de agentes creado por [xiaolai](https://github.com/xiaolai). Su auditoría ayudó a encontrar mejoras útiles en frontmatter de skills e higiene de dependencias.

---

## Contribuyendo

¡Las ideas también son contribuciones! Abre un [issue](https://github.com/study8677/repobrain/issues) para reportar bugs, sugerir funcionalidades o proponer arquitectura.

## Contribuidores

<table>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/Lling0000">
        <img src="https://github.com/Lling0000.png" width="80" /><br/>
        <b>⭐ Lling0000</b>
      </a><br/>
      <sub><b>Contribuidor Principal</b> · Sugerencias creativas · Administrador del proyecto · Ideación y feedback</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/devalexanderdaza">
        <img src="https://github.com/devalexanderdaza.png" width="80" /><br/>
        <b>Alexander Daza</b>
      </a><br/>
      <sub>Sandbox MVP · Workflows OpenSpec · Docs de análisis técnico · PHILOSOPHY</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/chenyi">
        <img src="https://github.com/chenyi.png" width="80" /><br/>
        <b>Chen Yi</b>
      </a><br/>
      <sub>Primer prototipo CLI · Refactor de 753 líneas · Extracción DummyClient · Docs quick-start</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/Subham-KRLX">
        <img src="https://github.com/Subham-KRLX.png" width="80" /><br/>
        <b>Subham Sangwan</b>
      </a><br/>
      <sub>Carga dinámica de herramientas (#4) · Protocolo swarm multi-agente (#3)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/shuofengzhang">
        <img src="https://github.com/shuofengzhang.png" width="80" /><br/>
        <b>shuofengzhang</b>
      </a><br/>
      <sub>Fix ventana de contexto de memoria · Manejo graceful de cierre MCP (#28)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/goodmorning10">
        <img src="https://github.com/goodmorning10.png" width="80" /><br/>
        <b>goodmorning10</b>
      </a><br/>
      <sub>Mejora de carga de contexto en <code>rb ask</code> — añadió CONTEXT.md, AGENTS.md y memory/*.md como fuentes de contexto (#29)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/BBear0115">
        <img src="https://github.com/BBear0115.png" width="80" /><br/>
        <b>BBear0115</b>
      </a><br/>
      <sub>Empaquetado de skills y mejoras de recuperación KG · Sincronización README multilingüe (#30)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/SunkenCost">
        <img src="https://github.com/SunkenCost.png" width="80" /><br/>
        <b>SunkenCost</b>
      </a><br/>
      <sub>Comando <code>rb clean</code> · Protección de entrada <code>__main__</code> (#37)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/aravindhbalaji04">
        <img src="https://github.com/aravindhbalaji04.png" width="80" /><br/>
        <b>Aravindh Balaji</b>
      </a><br/>
      <sub>Superficie de instrucciones unificada en torno a <code>AGENTS.md</code> (#41)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/xiaolai">
        <img src="https://github.com/xiaolai.png" width="80" /><br/>
        <b>xiaolai</b>
      </a><br/>
      <sub>Feedback de auditoría <a href="https://github.com/xiaolai/nlpm-for-claude">NLPM</a> · Fixes de frontmatter de skills · Revisión de higiene de dependencias (#51, #52, #53)</sub>
    </td>
  </tr>
</table>

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=study8677/repobrain&type=Date)](https://star-history.com/#study8677/repobrain&Date)

## Licencia

Licencia MIT. Ver [LICENSE](LICENSE) para detalles.

---

<div align="center">

**[📚 Documentación completa →](docs/es/)**

*Construido para la era del desarrollo AI-nativo*

Enlace amigo: [LINUX DO](https://linux.do/)

</div>

<sub>Antes se llamaba Antigravity Workspace Template.</sub>
