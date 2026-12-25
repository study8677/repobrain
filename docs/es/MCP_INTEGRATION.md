# 🔌 Guía de Integración de MCP

## 🌐 ¿Qué es MCP?

El [Protocolo de Contexto del Modelo (MCP)](https://modelcontextprotocol.io/) es un protocolo estandarizado para conectar aplicaciones de IA a fuentes externas de herramientas y datos. Con MCP, tu agente puede:

- 🔗 Conectarse a múltiples servidores MCP simultáneamente
- 🛠️ Usar cualquier herramienta expuesta por esos servidores
- 📊 Acceder a bases de datos, APIs, sistemas de archivos, navegadores y más
- 🔄 Fusionar herramientas remotas con locales de forma transparente

## 🚀 Configuración Rápida

### 1. Habilitar MCP en `.env`
```bash
MCP_ENABLED=true
RB_ALLOW_MCP=true
```

`MCP_ENABLED=true` hace visibles los servidores configurados para el engine.
`RB_ALLOW_MCP=true` es el opt-in explícito que permite a `rb-ask` conectar
servidores MCP externos automáticamente. Déjalo sin configurar salvo que confíes
en esos servidores.

### 2. Configurar Servidores en `mcp_servers.json`

```json
{
  "servers": [
    {
      "name": "github",
      "transport": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "enabled": true,
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "tu-token-de-github"
      }
    }
  ]
}
```

### 3. Consultar el Knowledge Hub
```bash
rb-ask "What MCP tools are available?" --workspace .
```

Cuando ambas variables están habilitadas, el pipeline de preguntas:
- 🔌 Se conectará a todos los servidores MCP habilitados
- 🔍 Descubrirá herramientas disponibles
- 📦 Las fusionará con herramientas locales
- ✅ Listo para usar

## 🏗️ Arquitectura

```mermaid
graph TD
    Agent[🤖 RepoBrain Agent] --> LocalTools[🛠️ Local Tools]
    Agent --> MCPManager[🔌 MCP Client Manager]
    MCPManager --> Server1[📡 GitHub MCP]
    MCPManager --> Server2[📡 Database MCP]
    MCPManager --> Server3[📡 Custom MCP]
    LocalTools --> |Fusionadas| AllTools[📦 All Available Tools]
    MCPManager --> |Fusionadas| AllTools
```

## 📡 Transportes Soportados

| Transporte | Descripción | Caso de Uso |
|-----------|-------------|----------|
| `stdio` | Entrada/Salida Estándar | Servidores locales, herramientas CLI |
| `http` | HTTP Transmisible (Streamable HTTP) | Servidores remotos, servicios en la nube |
| `streamable-http` | Alias de `http` | Igual que `http` |
| `sse` | Aceptado por compatibilidad; actualmente delega en el cliente Streamable HTTP | Configuraciones existentes con `sse` (no ofrece compatibilidad con servidores que solo hablen SSE heredado) |

## 🛠️ Herramientas MCP Integradas

Una vez que MCP está habilitado, estas herramientas auxiliares están automáticamente disponibles:

- **`list_mcp_servers()`** — Listar todos los servidores MCP conectados
- **`list_mcp_tools()`** — Enumerar todas las herramientas MCP disponibles
- **`get_mcp_tool_help(tool_name)`** — Mostrar ayuda/documentación para una herramienta
- **`mcp_health_check()`** — Verificar el estado de salud de todos los servidores

## 📋 Servidores Preconfigurados

`mcp_servers.json` incluye plantillas para estos servidores populares:

| Servidor | Descripción | Estado |
|---------|-------------|--------|
| 🗂️ **Filesystem** | Operaciones del sistema de archivos | Listo |
| 🐙 **GitHub** | Acceso a API de GitHub | Listo |
| 🗃️ **PostgreSQL** | Operaciones de base de datos | Listo |
| 🔍 **Brave Search** | Búsqueda web | Listo |
| 💾 **Memory** | Almacenamiento persistente | Listo |
| 🌐 **Puppeteer** | Automatización de navegador | Listo |
| 💬 **Slack** | Mensajería de Slack | Listo |

Habilita lo que necesites y agrega tus claves de API.

## 🔧 Crear Servidores MCP Personalizados

Crea tu propio servidor MCP usando el [SDK de MCP Python](https://github.com/modelcontextprotocol/python-sdk) con FastMCP:

```python
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Mi Servidor Personalizado")

@mcp.tool()
def mi_herramienta_personalizada(texto: str) -> str:
    """Analiza texto personalizado."""
    return f"Analizado: {texto}"

if __name__ == "__main__":
    mcp.run()
```

Regístralo en `mcp_servers.json`:

```json
{
  "name": "mi-servidor",
  "transport": "stdio",
  "command": "python",
  "args": ["ruta/a/mi_servidor.py"],
  "enabled": true
}
```

### Enviar Encabezados a un Servidor HTTP

Agrega `headers` a una entrada `http`, `streamable-http` o `sse`. Se envían en
cada solicitud a ese servidor:

```json
{
  "name": "team-tools",
  "transport": "http",
  "url": "https://mcp.example.com/mcp",
  "headers": {
    "X-Workspace": "demo"
  },
  "enabled": true
}
```

Los valores se envían tal cual, igual que los de `env`: los marcadores
`${VAR_NAME}` no se resuelven.

## 🔐 Consideraciones de Seguridad

- Usa variables de entorno para credenciales sensibles.
- La implementación actual pasa los valores de `env` tal como están en `mcp_servers.json`.
  No hay interpolación automática de placeholders tipo `${VAR}`.
- Los servidores MCP por stdio heredan el entorno del proceso padre y los valores
  `env` configurados. Trata cada servidor habilitado como código con permisos
  sobre el workspace local.

## 🧪 Prueba Rápida de Integración

```python
from repobrain_engine.mcp_client import MCPClientManagerSync

manager = MCPClientManagerSync(config_path="mcp_servers.json")
manager.initialize()
print(manager.get_status())
print(list(manager.get_all_tools_as_callables().keys()))
manager.shutdown()
```

---

**Siguiente:** [Protocolo de Swarm](SWARM_PROTOCOL.md) | [Índice Completo](README.md)
