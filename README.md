# Conector Firebird — Migração Seven

Serviço que abre bancos Firebird 2.x e 3.0 de clientes (.FDB, .FBK ou .ZIP) e oferece consultas somente leitura para o n8n gerar as planilhas de importação do ERP Seven.

- As imagens são construídas automaticamente pelo GitHub Actions (`.github/workflows/publicar-imagens.yml`) e publicadas em `ghcr.io/7boxsolutions-art/`.
- Para instalar: cole `stack-portainer.yml` no Portainer (Stacks → Add stack) e preencha o bloco do topo.
- Bancos enviados e planilhas geradas são apagados automaticamente após 72 horas (LGPD).

Detalhes técnicos em [LEIAME.md](LEIAME.md).
