# Conector Firebird para migração Seven (v1.2)

> **v1.2:** instalação sem SSH e sem `docker build`. As imagens são publicadas no GHCR pelo GitHub Actions (`.github/workflows/publicar-imagens.yml`) e a equipe só cola `stack-portainer.yml` no Portainer, preenchendo o bloco `x-config`. O passo a passo está em `../3_plano_aplicacao.md`. A seção "Instalação na VPS" abaixo descreve o caminho antigo (v1.1) e serve só de referência.
>
> **Novidades da v1.2:**
> - Limpeza automática para a LGPD. Bancos enviados são apagados após `APAGAR_BANCOS_APOS_HORAS` (padrão 72) e resultados após `APAGAR_RESULTADOS_APOS_DIAS` (padrão 30). O valor `0` desliga a limpeza.
> - Nova rota `POST /limpeza` (só com a chave principal), que roda a limpeza na hora.
> - Healthcheck na imagem.
> - Nenhuma rota ou campo da v1.1 mudou.

Ele faz o papel do DBeaver para o agente do n8n. Abre bancos Firebird 2.x e 3.0 de clientes (Gdoor, Dobes, 7Gestão, Bessani…) e oferece **somente consultas de leitura**.

## O que sobe

| Serviço | Para quê |
|---|---|
| `fb25` | Firebird 2.5. Abre bancos de Firebird 1.x, 2.0, 2.1 e 2.5 (ODS 10/11) |
| `fb30` | Firebird 3.0. Abre bancos de Firebird 3.0 (ODS 12) e restaura .FBK |
| `conector` | API + página de envio. Detecta a versão do arquivo e usa o servidor certo |

Os três compartilham um volume (`migracao_bancos`) onde ficam os bancos enviados.

## Instalação na VPS (Portainer / Swarm, ex.: SetupOrion)

1. Copie esta pasta para a VPS e construa a imagem:
   ```bash
   cd conector-firebird
   docker build -t conector-firebird:1.1 .
   ```
2. Descubra o nome da rede do n8n: `docker network ls` (é a mesma rede que aparece na stack do n8n).
3. Abra `stack-portainer.yml` e troque:
   - `SUA_REDE` pelo nome da rede;
   - `TROQUE_SENHA_FIREBIRD` (as 3 ocorrências) por uma senha forte;
   - `TROQUE_TOKEN_DO_CONECTOR` por uma chave longa (ex.: `openssl rand -hex 32`);
   - `conector.SEUDOMINIO.com.br` pelo subdomínio da página de envio. Aponte o DNS para a VPS;
   - confira se `websecure` e `letsencryptresolver` são os mesmos nomes usados nas labels da stack do n8n.
4. No Portainer: **Stacks → Add stack**, cole o arquivo e faça o deploy.
5. Teste: `https://conector.SEUDOMINIO.com.br/saude` deve mostrar as versões dos dois Firebird.

> Sem Swarm? Use `docker-compose.yml` + `.env` (copie de `.env.example`) e rode `docker compose up -d --build`.

## Configuração no n8n (uma vez)

1. **Credencial**: crie uma credencial *Header Auth* chamada `Conector Firebird (X-API-Key)`:
   - Name: `X-API-Key`
   - Value: o mesmo token do conector.

   Selecione essa credencial nos 8 nós HTTP do workflow **Migração Seven - Importação automática (Firebird)**.
2. **URL**: no nó **Configuração**, confira `url_conector`. O padrão `http://conector-firebird:8080` funciona quando o n8n está na mesma rede.

## Painel (v1.1)

A equipe usa o painel do n8n (`/webhook/painel-migracao`, workflow **Migração Seven - Painel**). O painel pede ao conector uma chave temporária (`POST /tokens`), envia os bancos direto ao conector e mostra as migrações salvas em `/resultados`.

## Uso no dia a dia (sem o painel)

1. Abra a página do conector, informe a chave, envie o `.FDB` / `.FBK` / `.ZIP` do cliente e copie o **ID**.
2. Abra o formulário do n8n (caminho `/form/migracao-seven`) e preencha:
   - empresa, ID do banco e o que migrar;
   - as instruções da operação;
   - o sistema de origem;
   - os padrões fiscais, que já vêm preenchidos conforme o sistema.
3. O agente testa o SQL do perfil no banco, corrige o que precisar e mostra a amostra. Revise, edite se quiser e aprove.
4. Baixe o ZIP com `importacao_produtos.xlsx`, `importacao_clientes.xlsx`, `importacao_fornecedores.xlsx` e `relatorio_auditoria.xlsx`.
5. Depois de importar no Seven, apague o banco do cliente no conector (`DELETE /bancos/{id}`) para não acumular arquivos.

## Adicionar ou corrigir um sistema

Edite a Data Table **Migração Seven - Perfis de origem** no n8n:
- um SQL por entidade, com os aliases no padrão (`NOME`, `VALOR_VENDA`, `CODIGO_BARRAS`, `RAZAO_SOCIAL`, `CPF_CNPJ`…);
- os padrões fiscais em `padroes_fiscais`.

O sistema novo aparece sozinho no formulário.

## API (todas exigem o cabeçalho `X-API-Key`, menos `/` e `/saude`)

| Método | Rota | Função |
|---|---|---|
| POST | `/bancos` | envia banco (multipart `arquivo`) |
| GET | `/bancos` · `/bancos/{id}` | lista / detalhes |
| DELETE | `/bancos/{id}` | apaga |
| GET | `/bancos/{id}/tabelas` | tabelas e views |
| GET | `/bancos/{id}/tabelas/{tabela}` | colunas |
| GET | `/bancos/{id}/buscar?termo=ncm` | procura tabelas/colunas |
| POST | `/bancos/{id}/contar` | `{"tabelas": ["RET051"]}` |
| POST | `/bancos/{id}/consulta` | `{"sql": "SELECT ...", "limite": 50, "charset": "WIN1252"}` |

Segurança: só `SELECT`/`WITH`, uma instrução por vez, sempre em transação somente leitura. Não publique as portas 3050 dos Firebird.
