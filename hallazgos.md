# Hallazgos — mcp-go

| Fecha | Severidad | Agente | Hallazgo |
|---|---|---|---|
| 2026-12-13 | media | samuel | `deployments/searxng-settings.yml` commitea `server.secret_key` en texto claro desde el settings base: rotarla y llevarla a un secreto de despliegue (no reproducible aquí por seguridad). |
