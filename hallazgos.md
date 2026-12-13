# Hallazgos — mcp-go

| Fecha | Severidad | Agente | Hallazgo |
|---|---|---|---|
| 2026-12-13 | media | samuel | ~~`deployments/searxng-settings.yml` commitea `server.secret_key` en texto claro desde el settings base: rotarla y llevarla a un secreto de despliegue (no reproducible aquí por seguridad).~~ — corregido 2026-12-13: samuel genera la nueva secret (hex 64, entregada fuera de git) y saca el valor del repo: settings con placeholder renderizado en arranque por `deployments/scripts/searxng-entrypoint.sh` (la imagen solo lee el settings montado; procedimiento y gate en la sección 8 de `RUNBOOK-deploy.md`); quedan por hacer en el despliegue: copiar el valor al `.env` del host y `docker compose up -d searxng` (greta, con el PR en la mano). |
