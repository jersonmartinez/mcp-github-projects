# GitHub Projects V2 — Servidor MCP

[English](README.md) · **Español** · [Sitio web](https://jersonmartinez.github.io/mcp-github-projects/)

[![CI](https://github.com/jersonmartinez/mcp-github-projects/actions/workflows/ci.yaml/badge.svg)](https://github.com/jersonmartinez/mcp-github-projects/actions/workflows/ci.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/docker-first-2496ED.svg?logo=docker&logoColor=white)](Dockerfile)

Servidor del Model Context Protocol (MCP) que permite a asistentes y agentes de
IA gestionar tableros de **GitHub Projects V2**: issues, campos, hitos,
etiquetas, sub-issues, pull requests, GitHub Actions, contenido del repositorio
y flujos de planificación. Está hecho con **Python 3.12** y **FastMCP 4.x**,
habla JSON-RPC por stdio o Streamable HTTP sin estado opcional, y se ejecuta en
un contenedor Docker, sin herramientas adicionales en el host.

Expone **188 herramientas con `MCP_ACCESS_LEVEL=full`**. Los perfiles de rol
reducen ese catálogo para desarrolladores, DevOps, gestión de proyecto,
comentaristas o solo lectura.

> Esta es la versión en español de [README.md](README.md). La referencia técnica
> detallada (`docs/`) está en inglés y se enlaza desde aquí. Si algo difiere,
> prevalece el texto en inglés.

---

## Mapa de documentación

| Quiero… | Leer |
|---|---|
| Instalar y conectar un cliente | [Inicio rápido](#inicio-rápido), [docs/SETUP.md](docs/SETUP.md) |
| Que un LLM o agente use bien el servidor | [docs/LLM_GUIDE.md](docs/LLM_GUIDE.md) |
| Ver todas las herramientas | [docs/TOOLS.md](docs/TOOLS.md), [docs/USAGE.md](docs/USAGE.md) |
| Entender los permisos | [docs/CAPABILITIES.md](docs/CAPABILITIES.md), [docs/MULTI_SCOPE_CONFIGURATION.md](docs/MULTI_SCOPE_CONFIGURATION.md) |
| Escribir archivos y workflows con seguridad | [docs/SECURE_PUBLISHING.md](docs/SECURE_PUBLISHING.md), [docs/DEVOPS_WORKFLOWS.md](docs/DEVOPS_WORKFLOWS.md) |
| Desplegar con endurecimiento | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| Fijar y verificar un release | [docs/RELEASE_VERIFICATION.md](docs/RELEASE_VERIFICATION.md), [docs/RELEASING.md](docs/RELEASING.md) |
| Publicar el sitio o la entrada del registro | [docs/PAGES_AND_REGISTRY.md](docs/PAGES_AND_REGISTRY.md) |
| Resolver un problema | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |

---

## Características

- **Más de 100 herramientas** para descubrimiento, tableros, ciclo de vida de
  issues y dependencias, hitos, etiquetas, sub-issues y planificación.
- **Proyectos de organización y de usuario** con detección automática
  (`GH_PROJECT_OWNER_TYPE=auto`) y varios tableros por organización.
- **Niveles de acceso**: `MCP_ACCESS_LEVEL=read|write|full` decide qué
  herramientas se registran. Una herramienta oculta es invisible para el cliente.
- **Perfiles de rol**: `MCP_TOOL_PROFILE=full|developer|devops|project_manager|read_only|commenter`.
- **Bloqueo de alcance**: `GH_PROJECT_SCOPE_LOCK=true` limita cada herramienta al
  propietario, repositorio y proyecto configurados.
- **Mínimo privilegio**: cada herramienta se asocia a una capacidad documentada
  ([docs/CAPABILITIES.md](docs/CAPABILITIES.md)).
- **Escrituras seguras**: planes `dry_run`, confirmaciones, rutas protegidas y
  concurrencia optimista ([docs/SECURE_PUBLISHING.md](docs/SECURE_PUBLISHING.md)).
- **Cadena de suministro**: imagen base fijada por digest, dependencias con hash,
  releases multi-arquitectura con SBOM y procedencia.

---

## Inicio rápido

Necesitas Docker y un token de GitHub.

### 1. Obtener la imagen

```bash
docker build -t mcp-github-projects:latest .   # o: make build
```

O descarga un release fijo (recomendado en producción), sustituyendo
`<versión>` por una de las [versiones publicadas](https://github.com/jersonmartinez/mcp-github-projects/releases):

```bash
docker pull ghcr.io/jersonmartinez/mcp-github-projects:<versión>
```

### 2. Configurar el destino

```bash
cp .env.example .env
```

```dotenv
GITHUB_TOKEN=<tu token; nunca lo subas al repositorio>
GH_PROJECT_ORG_NAME=my-org          # organización o usuario
GH_PROJECT_REPO_NAME=my-repo
GH_PROJECT_PROJECT_NUMBER=1
GH_PROJECT_OWNER_TYPE=auto
MCP_ACCESS_LEVEL=read               # empieza en solo lectura
GH_PROJECT_SCOPE_LOCK=true
```

Permisos del token:

- **PAT clásico**: `repo`, `project`, `read:org`.
- **PAT de grano fino**: Issues (RW), Projects (RW), Organization → Projects (RW),
  Organization → Members (R).

Para editar workflows hace falta además el alcance `workflow`; usa un token
aparte ([docs/DEVOPS_WORKFLOWS.md](docs/DEVOPS_WORKFLOWS.md)).

### 3. Verificar

```bash
make verify
```

### 4. Conectar el cliente MCP

```json
{
  "mcpServers": {
    "github-projects": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "--env-file", "/ruta/absoluta/.env",
        "mcp-github-projects:latest",
        "python", "server.py"
      ]
    }
  }
}
```

Las credenciales se pasan con `--env-file`; el JSON no contiene secretos. Para
varios repositorios usa un servidor con bloqueo de alcance por destino
([docs/MULTI_SCOPE_CONFIGURATION.md](docs/MULTI_SCOPE_CONFIGURATION.md)).

---

## Permisos y mínimo privilegio

Cuatro controles independientes, cada uno solo puede **quitar** capacidad:

1. **Token de GitHub**: el techo lo fija GitHub.
2. **`MCP_ACCESS_LEVEL`**: `read` (solo lectura), `write` (por defecto: crear,
   actualizar, cerrar, archivar, mover, fusionar y despachar) y `full` (añade
   borrados permanentes, cada uno con `confirm: true`).
3. **`MCP_TOOL_PROFILE`**: catálogo por rol.
4. **`GH_PROJECT_SCOPE_LOCK`**: solo el destino configurado.

Recomendación: empieza con `read`, y pasa a `write` con un perfil y el bloqueo de
alcance cuando confíes en la configuración. Llama a `server_info` para ver el
nivel efectivo, sin exponer credenciales.

## Flujos de trabajo y workflows de CI/CD

Los archivos `.github/workflows/**` son rutas protegidas. El flujo seguro es:
inspeccionar → planificar (`dry_run`) → confirmar → aplicar en una rama con el
head esperado → abrir un pull request para revisión humana. Nunca se escribe en
la rama por defecto. Las escrituras de workflows están desactivadas hasta que el
operador define `GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION=true`. Detalles
y lista de verificación en [docs/DEVOPS_WORKFLOWS.md](docs/DEVOPS_WORKFLOWS.md).

## Versiones y releases

Versionado semántico. Cada release es la etiqueta `vX.Y.Z` con una imagen
`X.Y.Z`, `X.Y` y `latest`. Fija la versión exacta o su digest en producción y
verifica con [docs/RELEASE_VERIFICATION.md](docs/RELEASE_VERIFICATION.md).

## Arquitectura

```text
Cliente MCP (stdio / Streamable HTTP)
        │
server.py     FastMCP: registra las herramientas permitidas
        │
tools/        herramientas delgadas y declarativas
        │
services/     lógica de proyecto, issues, campos y descubrimiento
        │
clients/      GraphQL con pool, REST directo, respaldo con gh, cachés
        │
GitHub        GraphQL v4 (Projects V2) + REST v3
```

`core/` agrupa lo transversal: configuración validada, autenticación, niveles de
acceso, perfiles, límites HTTP y redacción de secretos. Diagramas en el
[sitio web](https://jersonmartinez.github.io/mcp-github-projects/es/).

## Desarrollo

Todo corre en Docker; el `Makefile` es la interfaz (`make help`). Antes de abrir
un PR ejecuta `make validate`. Consulta [CONTRIBUTING.md](CONTRIBUTING.md) y
[AGENTS.md](AGENTS.md).

## Seguridad y licencia

Para reportar vulnerabilidades, lee [SECURITY.md](SECURITY.md). Licencia
[MIT](LICENSE).
