"""
Conector universal Firebird (2.x e 3.0) para migrações Seven / n8n.

É o "DBeaver" do agente de migração: recebe o banco do cliente (.FDB, .GDB,
.FBK ou .ZIP), descobre a versão, abre no servidor Firebird certo e oferece
ações SOMENTE DE LEITURA para o n8n:

  GET    /saude                               status dos servidores
  GET    /                                    página de envio de bancos
  POST   /bancos                              envia um banco (multipart "arquivo")
  GET    /bancos                              lista bancos enviados
  GET    /bancos/{id}                         dados de um banco
  DELETE /bancos/{id}                         apaga um banco enviado
  GET    /bancos/{id}/tabelas                 lista tabelas e views
  GET    /bancos/{id}/tabelas/{tabela}        colunas de uma tabela
  GET    /bancos/{id}/buscar?termo=ncm        procura tabelas/colunas pelo nome
  POST   /bancos/{id}/contar                  {"tabelas": [...]} -> nº de linhas
  POST   /bancos/{id}/consulta                {"sql": "...", "limite": 50}
  POST   /tokens                              chave temporária (só com a chave principal)
  POST   /resultados/{id}                     guarda planilhas e relatório de uma migração
  GET    /resultados[/{id}[/arquivos/{nome}]] lista, detalha e baixa resultados
  DELETE /resultados/{id}                     apaga um resultado
  POST   /limpeza                             roda a limpeza automática agora (só chave principal)

Limpeza automática (LGPD, v1.2): bancos enviados são apagados após APAGAR_BANCOS_APOS_HORAS
(padrão 72) e resultados após APAGAR_RESULTADOS_APOS_DIAS (padrão 3 = 72 h). Valor 0 desliga.
A verificação roda ao iniciar e a cada LIMPEZA_INTERVALO_MINUTOS (padrão 60).

Todas as rotas (menos / e /saude) exigem a chave: cabeçalho X-API-Key ou ?chave=.
A chave pode ser a principal (CONECTOR_TOKEN) ou uma temporária criada em /tokens.
"""
import datetime as dt
import decimal
import base64
import json
import logging
import os
import secrets
import re
import shutil
import struct
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager

import fdb
import fdb.services
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

TOKEN = os.environ.get("CONECTOR_TOKEN", "")
FB_SENHA = os.environ.get("FB_SENHA", "masterkey")
FB_USUARIO = os.environ.get("FB_USUARIO", "SYSDBA")
DADOS = os.environ.get("PASTA_DADOS", "/dados")              # pasta neste container
PASTA_NO_SERVIDOR = os.environ.get("PASTA_NO_SERVIDOR", "/firebird/data")  # mesma pasta nos containers Firebird
MOTORES = {
    "fb25": os.environ.get("HOST_FB25", "fb25"),
    "fb30": os.environ.get("HOST_FB30", "fb30"),
}
LIB = os.environ.get("FB_LIB", "libfbclient.so.2")
LIMITE_MAX = int(os.environ.get("LIMITE_MAX_LINHAS", "300000"))


def _numero_env(nome: str, padrao: float) -> float:
    """Lê um número de variável de ambiente; valor vazio ou inválido usa o padrão."""
    try:
        v = float(os.environ.get(nome, "").strip() or padrao)
        return v if v >= 0 else padrao
    except ValueError:
        return padrao


APAGAR_BANCOS_APOS_HORAS = _numero_env("APAGAR_BANCOS_APOS_HORAS", 72)          # 0 = nunca apagar
APAGAR_RESULTADOS_APOS_DIAS = _numero_env("APAGAR_RESULTADOS_APOS_DIAS", 3)    # 0 = nunca apagar
LIMPEZA_INTERVALO_MINUTOS = max(1.0, _numero_env("LIMPEZA_INTERVALO_MINUTOS", 60))
log = logging.getLogger("uvicorn.error")   # aparece nos logs do serviço no Portainer


@asynccontextmanager
async def ciclo_de_vida(_app):
    """Ao iniciar, liga a limpeza automática numa linha de execução separada."""
    parar = threading.Event()

    def laco():
        while not parar.is_set():
            try:
                r = limpar_antigos()
                if r["bancos_apagados"] or r["resultados_apagados"]:
                    log.info("Limpeza automática: %s", r)
            except Exception as e:  # noqa - a limpeza nunca derruba o conector
                log.warning("Falha na limpeza automática: %s", e)
            parar.wait(LIMPEZA_INTERVALO_MINUTOS * 60)

    threading.Thread(target=laco, name="limpeza", daemon=True).start()
    yield
    parar.set()


app = FastAPI(title="Conector Firebird - Migração Seven", version="1.2", lifespan=ciclo_de_vida)
# O painel do n8n roda num iframe isolado (origem "null"): libera CORS para qualquer origem.
# Todas as rotas continuam exigindo a chave (principal ou temporária).
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Content-Disposition"])
RESULTADOS = os.path.join(DADOS, "_resultados")
TOKENS: dict = {}  # chave temporária -> validade (timestamp)


# ----------------------------------------------------------------- segurança
def chave_valida(chave: str) -> bool:
    if TOKEN and chave and secrets.compare_digest(chave, TOKEN):
        return True
    agora = time.time()
    for t, validade in list(TOKENS.items()):
        if validade < agora:
            TOKENS.pop(t, None)
    return bool(chave) and chave in TOKENS


def autenticar(x_api_key: str = Header(default=""), chave: str = Query(default="")):
    """Aceita a chave no cabeçalho X-API-Key ou em ?chave= (usado nos links de download)."""
    if not TOKEN:
        raise HTTPException(500, "CONECTOR_TOKEN não configurado no servidor")
    if not chave_valida(x_api_key or chave):
        raise HTTPException(401, "Chave inválida ou expirada")


def so_chave_principal(x_api_key: str = Header(default="")):
    if not TOKEN or not secrets.compare_digest(x_api_key or "", TOKEN):
        raise HTTPException(401, "Esta rota exige a chave principal (X-API-Key)")


PROIBIDAS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|UPSERT|EXECUTE|EXEC|ALTER|CREATE|DROP|RECREATE|GRANT|REVOKE|"
    r"COMMIT|ROLLBACK|SET\s+GENERATOR|SET\s+TRANSACTION|DECLARE|COMMENT\s+ON)\b",
    re.I,
)


def limpar_sql(sql: str) -> str:
    """Aceita só uma instrução SELECT/WITH. A transação também é somente leitura."""
    s = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    s = re.sub(r"--[^\n]*", " ", s).strip().rstrip(";").strip()
    sem_textos = re.sub(r"'(?:[^']|'')*'", "''", s)
    if ";" in sem_textos:
        raise HTTPException(400, "Envie apenas uma consulta por vez (sem ';' no meio).")
    if not re.match(r"^(SELECT|WITH)\b", sem_textos, re.I):
        raise HTTPException(400, "Só são permitidas consultas SELECT ou WITH.")
    m = PROIBIDAS.search(re.sub(r'"[^"]*"', '""', sem_textos))
    if m:
        raise HTTPException(400, f"Comando não permitido na consulta: {m.group(1).upper()}")
    return s


# ----------------------------------------------------------------- bancos
def ler_ods(caminho: str) -> int:
    with open(caminho, "rb") as f:
        h = f.read(20)
    if len(h) < 20:
        raise HTTPException(400, "Arquivo muito pequeno para ser um banco Firebird.")
    return struct.unpack("<H", h[18:20])[0] & 0x7FFF


def motor_por_ods(ods: int) -> str:
    if ods in (10, 11):
        return "fb25"      # Firebird 1.x, 2.0, 2.1 e 2.5
    if ods == 12:
        return "fb30"      # Firebird 3.0
    raise HTTPException(
        400, f"ODS {ods} não suportado (13 = Firebird 4/5). Adicione um servidor Firebird 4 ao conector."
    )


def meta_path(bid):
    return os.path.join(DADOS, bid, "meta.json")


def ler_meta(bid: str) -> dict:
    if not re.fullmatch(r"[a-z0-9\-]{6,40}", bid or ""):
        raise HTTPException(400, "id de banco inválido")
    try:
        with open(meta_path(bid), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise HTTPException(404, f"Banco {bid} não encontrado")


def conectar(bid: str, charset: str = "WIN1252"):
    m = ler_meta(bid)
    dsn = f"{MOTORES[m['motor']]}:{PASTA_NO_SERVIDOR}/{bid}/banco.fdb"
    try:
        return fdb.connect(
            dsn=dsn, user=FB_USUARIO, password=FB_SENHA, charset=charset,
            fb_library_name=LIB, isolation_level=fdb.ISOLATION_LEVEL_READ_COMMITED_RO,
        )
    except fdb.DatabaseError as e:
        raise HTTPException(502, f"Não consegui abrir o banco no {m['motor']}: {erro_fb(e)}")


def erro_fb(e) -> str:
    a = e.args
    return " ".join(str(x) for x in a if isinstance(x, str)).replace("\n", " ").strip() or str(e)


def valor(v):
    if isinstance(v, decimal.Decimal):
        return format(v, "f")
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, bytes):
        return v.decode("cp1252", errors="replace")
    if hasattr(v, "read"):            # BLOB em modo stream
        b = v.read()
        return b.decode("cp1252", errors="replace") if isinstance(b, bytes) else b
    return v


def executar(bid: str, sql: str, limite: int, charset: str):
    try:
        con = conectar(bid, charset)
    except HTTPException:
        raise
    try:
        cur = con.cursor()
        t0 = time.time()
        try:
            cur.execute(sql)
        except fdb.DatabaseError as e:
            raise HTTPException(422, f"Erro do Firebird: {erro_fb(e)}")
        cols = [d[0] for d in cur.description or []]
        linhas, truncado = [], False
        while True:
            try:
                lote = cur.fetchmany(1000)
            except UnicodeDecodeError:
                raise HTTPException(
                    422, f"Texto com caracteres fora do {charset}. Tente charset ISO8859_1 ou UTF8."
                )
            except fdb.DatabaseError as e:
                raise HTTPException(422, f"Erro do Firebird ao ler linhas: {erro_fb(e)}")
            if not lote:
                break
            for r in lote:
                if len(linhas) >= limite:
                    truncado = True
                    break
                linhas.append({c: valor(v) for c, v in zip(cols, r)})
            if truncado:
                break
        return {
            "colunas": cols, "linhas": linhas, "quantidade": len(linhas),
            "truncado": truncado, "segundos": round(time.time() - t0, 2),
        }
    finally:
        try:
            con.rollback()
            con.close()
        except Exception:
            pass


# ----------------------------------------------------------------- rotas
@app.get("/saude")
def saude():
    out = {}
    for nome, host in MOTORES.items():
        try:
            svc = fdb.services.connect(host=host, user=FB_USUARIO, password=FB_SENHA)
            out[nome] = svc.get_server_version()
            svc.close()
        except Exception as e:  # noqa
            out[nome] = f"indisponível: {erro_fb(e) if isinstance(e, fdb.DatabaseError) else e}"
    return out


@app.post("/bancos", dependencies=[Depends(autenticar)])
async def enviar_banco(arquivo: UploadFile = File(...), descricao: str = ""):
    bid = uuid.uuid4().hex[:12]
    pasta = os.path.join(DADOS, bid)
    os.makedirs(pasta)
    os.chmod(pasta, 0o777)
    bruto = os.path.join(pasta, "envio.tmp")
    with open(bruto, "wb") as f:
        while bloco := await arquivo.read(8 * 1024 * 1024):
            f.write(bloco)
    nome = arquivo.filename or "banco"
    destino = os.path.join(pasta, "banco.fdb")
    try:
        if zipfile.is_zipfile(bruto):
            with zipfile.ZipFile(bruto) as z:
                cands = [i for i in z.infolist() if re.search(r"\.(fdb|gdb|fbk|gbk)$", i.filename, re.I)]
                if not cands:
                    raise HTTPException(400, "O ZIP não contém arquivo .FDB/.GDB/.FBK.")
                maior = max(cands, key=lambda i: i.file_size)
                ext = os.path.splitext(maior.filename)[1].lower()
                alvo = destino if ext in (".fdb", ".gdb") else os.path.join(pasta, "backup.fbk")
                with z.open(maior) as src, open(alvo, "wb") as dst:
                    shutil.copyfileobj(src, dst, 8 * 1024 * 1024)
                nome = f"{nome} -> {os.path.basename(maior.filename)}"
            os.remove(bruto)
        else:
            ext = os.path.splitext(nome)[1].lower()
            os.replace(bruto, destino if ext not in (".fbk", ".gbk") else os.path.join(pasta, "backup.fbk"))

        fbk = os.path.join(pasta, "backup.fbk")
        if os.path.exists(fbk):
            os.chmod(fbk, 0o666)
            svc = fdb.services.connect(host=MOTORES["fb30"], user=FB_USUARIO, password=FB_SENHA)
            svc.restore(f"{PASTA_NO_SERVIDOR}/{bid}/backup.fbk", f"{PASTA_NO_SERVIDOR}/{bid}/banco.fdb")
            svc.wait()
            svc.close()
            os.remove(fbk)
            if not os.path.exists(destino):
                raise HTTPException(422, "A restauração do .FBK não gerou o banco. Verifique o arquivo.")

        os.chmod(destino, 0o666)
        ods = ler_ods(destino)
        motor = motor_por_ods(ods)
        meta = {
            "id": bid, "arquivo_original": nome, "descricao": descricao, "ods": ods, "motor": motor,
            "tamanho_mb": round(os.path.getsize(destino) / 1048576, 1),
            "enviado_em": dt.datetime.now().isoformat(timespec="seconds"),
        }
        with open(meta_path(bid), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        # teste de abertura
        con = conectar(bid)
        con.close()
        return meta
    except Exception:
        shutil.rmtree(pasta, ignore_errors=True)
        raise


@app.get("/bancos", dependencies=[Depends(autenticar)])
def listar_bancos():
    out = []
    for bid in sorted(os.listdir(DADOS)):
        try:
            out.append(ler_meta(bid))
        except HTTPException:
            pass
    out = sorted(out, key=lambda m: m["enviado_em"], reverse=True)
    return {"quantidade": len(out), "bancos": out}


@app.get("/bancos/{bid}", dependencies=[Depends(autenticar)])
def ver_banco(bid: str):
    return ler_meta(bid)


@app.delete("/bancos/{bid}", dependencies=[Depends(autenticar)])
def apagar_banco(bid: str):
    ler_meta(bid)
    shutil.rmtree(os.path.join(DADOS, bid), ignore_errors=True)
    return {"apagado": bid}


SQL_TABELAS = """
SELECT TRIM(r.RDB$RELATION_NAME) AS NOME,
       CASE WHEN r.RDB$VIEW_BLR IS NULL THEN 'TABELA' ELSE 'VIEW' END AS TIPO,
       (SELECT COUNT(*) FROM RDB$RELATION_FIELDS f WHERE f.RDB$RELATION_NAME = r.RDB$RELATION_NAME) AS COLUNAS
FROM RDB$RELATIONS r
WHERE COALESCE(r.RDB$SYSTEM_FLAG, 0) = 0
ORDER BY 1"""

SQL_COLUNAS = """
SELECT TRIM(rf.RDB$RELATION_NAME) AS TABELA, TRIM(rf.RDB$FIELD_NAME) AS COLUNA,
       f.RDB$FIELD_TYPE AS TIPO, f.RDB$FIELD_SUB_TYPE AS SUBTIPO,
       COALESCE(f.RDB$CHARACTER_LENGTH, f.RDB$FIELD_LENGTH) AS TAMANHO,
       f.RDB$FIELD_PRECISION AS PRECISAO, f.RDB$FIELD_SCALE AS ESCALA,
       COALESCE(rf.RDB$NULL_FLAG, f.RDB$NULL_FLAG, 0) AS OBRIGATORIA,
       TRIM(cs.RDB$CHARACTER_SET_NAME) AS CHARSET,
       rf.RDB$FIELD_POSITION AS POSICAO
FROM RDB$RELATION_FIELDS rf
JOIN RDB$FIELDS f ON f.RDB$FIELD_NAME = rf.RDB$FIELD_SOURCE
LEFT JOIN RDB$CHARACTER_SETS cs ON cs.RDB$CHARACTER_SET_ID = f.RDB$CHARACTER_SET_ID
WHERE {filtro}
ORDER BY rf.RDB$RELATION_NAME, rf.RDB$FIELD_POSITION"""

TIPOS = {7: "SMALLINT", 8: "INTEGER", 10: "FLOAT", 12: "DATE", 13: "TIME", 14: "CHAR", 16: "BIGINT",
         23: "BOOLEAN", 27: "DOUBLE PRECISION", 35: "TIMESTAMP", 37: "VARCHAR", 261: "BLOB"}


def precisa_aspas(nome: str) -> bool:
    return not re.fullmatch(r"[A-Z][A-Z0-9_$]*", nome)


def fmt_colunas(linhas):
    out = []
    for r in linhas:
        t = TIPOS.get(r["TIPO"], str(r["TIPO"]))
        if r["ESCALA"] and int(r["ESCALA"]) < 0 and r["TIPO"] in (7, 8, 16):
            t = f"NUMERIC({r['PRECISAO'] or 18},{-int(r['ESCALA'])})"
        elif r["TIPO"] in (14, 37):
            t = f"{t}({r['TAMANHO']})"
        elif r["TIPO"] == 261:
            t = "BLOB TEXTO" if r["SUBTIPO"] == 1 else "BLOB BINÁRIO"
        nome = r["COLUNA"]
        out.append({
            "tabela": r["TABELA"], "coluna": nome, "tipo": t, "charset": r["CHARSET"],
            "obrigatoria": bool(r["OBRIGATORIA"]),
            "usar_no_sql": f'"{nome}"' if precisa_aspas(nome) else nome,
        })
    return out


@app.get("/bancos/{bid}/tabelas", dependencies=[Depends(autenticar)])
def tabelas(bid: str):
    r = executar(bid, SQL_TABELAS, 100000, "WIN1252")["linhas"]
    for t in r:
        t["usar_no_sql"] = f'"{t["NOME"]}"' if precisa_aspas(t["NOME"]) else t["NOME"]
    return {"banco": ler_meta(bid), "quantidade": len(r), "tabelas": r}


def resolver_tabela(bid: str, tabela: str) -> str:
    """Acha o nome real da tabela (exato ou em maiúsculas), como está no RDB$RELATIONS."""
    t = tabela.strip().strip('"')
    if not re.fullmatch(r"[A-Za-z0-9_$ ]{1,63}", t):
        raise HTTPException(400, f"Nome de tabela inválido: {tabela}")
    r = executar(bid, "SELECT TRIM(RDB$RELATION_NAME) AS NOME FROM RDB$RELATIONS "
                      f"WHERE RDB$RELATION_NAME IN ('{t}', '{t.upper()}')", 5, "WIN1252")["linhas"]
    if not r:
        raise HTTPException(404, f"Tabela {tabela} não existe. Use /tabelas ou /buscar.")
    nomes = [x["NOME"] for x in r]
    return t if t in nomes else nomes[0]


@app.get("/bancos/{bid}/tabelas/{tabela}", dependencies=[Depends(autenticar)])
def colunas(bid: str, tabela: str):
    nome = resolver_tabela(bid, tabela)
    r = executar(bid, SQL_COLUNAS.format(filtro=f"rf.RDB$RELATION_NAME = '{nome}'"), 5000, "WIN1252")["linhas"]
    return {"tabela": nome, "usar_no_sql": f'"{nome}"' if precisa_aspas(nome) else nome,
            "colunas": fmt_colunas(r)}


@app.get("/bancos/{bid}/buscar", dependencies=[Depends(autenticar)])
def buscar(bid: str, termo: str):
    t = re.sub(r"[^A-Za-z0-9_$%]", "", termo).upper()
    if not t:
        raise HTTPException(400, "termo vazio")
    filtro = (f"(UPPER(rf.RDB$FIELD_NAME) LIKE '%{t}%' OR UPPER(rf.RDB$RELATION_NAME) LIKE '%{t}%') "
              f"AND rf.RDB$RELATION_NAME NOT STARTING WITH 'RDB$' AND rf.RDB$RELATION_NAME NOT STARTING WITH 'MON$'")
    r = executar(bid, SQL_COLUNAS.format(filtro=filtro), 500, "WIN1252")["linhas"]
    return {"termo": termo, "quantidade": len(r), "colunas": fmt_colunas(r)}


class Contar(BaseModel):
    tabelas: list[str]


@app.post("/bancos/{bid}/contar", dependencies=[Depends(autenticar)])
def contar(bid: str, corpo: Contar):
    out = {}
    for t in corpo.tabelas[:50]:
        try:
            nome = resolver_tabela(bid, t)
            out[t] = executar(bid, f'SELECT COUNT(*) AS N FROM "{nome}"', 1, "WIN1252")["linhas"][0]["N"]
        except HTTPException as e:
            out[t] = e.detail
    return out


class Consulta(BaseModel):
    sql: str
    limite: int = 50
    charset: str = "WIN1252"


@app.post("/bancos/{bid}/consulta", dependencies=[Depends(autenticar)])
def consulta(bid: str, corpo: Consulta):
    sql = limpar_sql(corpo.sql)
    if corpo.charset.upper() not in ("WIN1252", "ISO8859_1", "UTF8", "NONE"):
        raise HTTPException(400, "charset deve ser WIN1252, ISO8859_1, UTF8 ou NONE")
    lim = max(1, min(corpo.limite, LIMITE_MAX))
    return executar(bid, sql, lim, corpo.charset.upper())


# ----------------------------------------------------------------- chaves temporárias
class PedidoToken(BaseModel):
    minutos: int = 240


@app.post("/tokens", dependencies=[Depends(so_chave_principal)])
def criar_token(corpo: PedidoToken):
    """Gera uma chave temporária (usada pelo painel do n8n, que não pode guardar a chave principal)."""
    minutos = max(5, min(corpo.minutos, 24 * 60))
    t = secrets.token_urlsafe(32)
    TOKENS[t] = time.time() + minutos * 60
    return {"token": t, "expira_em_minutos": minutos}


# ----------------------------------------------------------------- resultados das migrações
def pasta_resultado(rid: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", rid or ""):
        raise HTTPException(400, "id de resultado inválido")
    return os.path.join(RESULTADOS, rid)


def nome_seguro(nome: str) -> str:
    n = os.path.basename(nome or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.\- ]{1,120}", n) or n.startswith("."):
        raise HTTPException(400, f"Nome de arquivo inválido: {nome}")
    return n


class Arquivo(BaseModel):
    nome: str
    base64: str


class Resultado(BaseModel):
    empresa: str = ""
    sistema: str = ""
    banco_id: str = ""
    resumo: str = ""
    total_alertas: int = 0
    auditoria: list = []
    previas: dict = {}
    arquivos: list[Arquivo] = []


@app.post("/resultados/{rid}", dependencies=[Depends(autenticar)])
def salvar_resultado(rid: str, corpo: Resultado):
    pasta = pasta_resultado(rid)
    os.makedirs(pasta, exist_ok=True)
    nomes = []
    for a in corpo.arquivos:
        n = nome_seguro(a.nome)
        with open(os.path.join(pasta, n), "wb") as f:
            f.write(base64.b64decode(a.base64))
        nomes.append(n)
    meta = corpo.model_dump(exclude={"arquivos"})
    meta.update({"id": rid, "criado_em": dt.datetime.now().isoformat(timespec="seconds"),
                 "arquivos": [{"nome": n, "tamanho_kb": round(os.path.getsize(os.path.join(pasta, n)) / 1024, 1)} for n in nomes]})
    with open(os.path.join(pasta, "resultado.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return {"salvo": rid, "arquivos": nomes}


def ler_resultado(rid: str) -> dict:
    try:
        with open(os.path.join(pasta_resultado(rid), "resultado.json"), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise HTTPException(404, f"Resultado {rid} não encontrado")


@app.get("/resultados", dependencies=[Depends(autenticar)])
def listar_resultados():
    out = []
    if os.path.isdir(RESULTADOS):
        for rid in os.listdir(RESULTADOS):
            try:
                m = ler_resultado(rid)
            except HTTPException:
                continue
            out.append({k: m.get(k) for k in ("id", "empresa", "sistema", "banco_id", "resumo", "total_alertas", "criado_em", "arquivos")})
    out.sort(key=lambda m: m.get("criado_em") or "", reverse=True)
    return {"quantidade": len(out), "resultados": out}


@app.get("/resultados/{rid}", dependencies=[Depends(autenticar)])
def ver_resultado(rid: str):
    return ler_resultado(rid)


@app.get("/resultados/{rid}/arquivos/{nome}", dependencies=[Depends(autenticar)])
def baixar_arquivo(rid: str, nome: str):
    caminho = os.path.join(pasta_resultado(rid), nome_seguro(nome))
    if not os.path.isfile(caminho) or nome == "resultado.json":
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(caminho, filename=os.path.basename(caminho))


@app.delete("/resultados/{rid}", dependencies=[Depends(autenticar)])
def apagar_resultado(rid: str):
    ler_resultado(rid)
    shutil.rmtree(pasta_resultado(rid), ignore_errors=True)
    return {"apagado": rid}


# ----------------------------------------------------------------- limpeza automática (LGPD)
def _idade_horas(caminho: str, agora: float) -> float:
    return (agora - os.path.getmtime(caminho)) / 3600


def _idade_pasta_horas(pasta: str, agora: float) -> float:
    """Idade pela modificação mais recente da pasta ou de qualquer arquivo dentro dela
    (assim um envio ainda em andamento nunca é apagado)."""
    mais_recente = os.path.getmtime(pasta)
    for raiz, _dirs, arquivos in os.walk(pasta):
        for a in arquivos:
            try:
                mais_recente = max(mais_recente, os.path.getmtime(os.path.join(raiz, a)))
            except OSError:
                pass
    return (agora - mais_recente) / 3600


def limpar_antigos(agora: float | None = None) -> dict:
    """Apaga bancos enviados há mais de APAGAR_BANCOS_APOS_HORAS e resultados há mais de
    APAGAR_RESULTADOS_APOS_DIAS. A idade do banco conta a partir do envio (meta.json);
    pastas de envios que falharam (sem meta.json) contam pela última modificação."""
    agora = agora or time.time()
    bancos, resultados = [], []
    if APAGAR_BANCOS_APOS_HORAS > 0 and os.path.isdir(DADOS):
        for bid in os.listdir(DADOS):
            pasta = os.path.join(DADOS, bid)
            if not os.path.isdir(pasta) or not re.fullmatch(r"[a-z0-9\-]{6,40}", bid):
                continue                   # ignora _resultados e qualquer outra coisa
            try:
                meta = os.path.join(pasta, "meta.json")
                idade = _idade_horas(meta, agora) if os.path.exists(meta) else _idade_pasta_horas(pasta, agora)
            except OSError:
                continue
            if idade >= APAGAR_BANCOS_APOS_HORAS:
                shutil.rmtree(pasta, ignore_errors=True)
                bancos.append(bid)
    if APAGAR_RESULTADOS_APOS_DIAS > 0 and os.path.isdir(RESULTADOS):
        for rid in os.listdir(RESULTADOS):
            pasta = os.path.join(RESULTADOS, rid)
            if not os.path.isdir(pasta):
                continue
            try:
                ref = os.path.join(pasta, "resultado.json")
                idade = _idade_horas(ref, agora) if os.path.exists(ref) else _idade_pasta_horas(pasta, agora)
            except OSError:
                continue
            if idade >= APAGAR_RESULTADOS_APOS_DIAS * 24:
                shutil.rmtree(pasta, ignore_errors=True)
                resultados.append(rid)
    return {"bancos_apagados": bancos, "resultados_apagados": resultados,
            "regras": {"apagar_bancos_apos_horas": APAGAR_BANCOS_APOS_HORAS,
                       "apagar_resultados_apos_dias": APAGAR_RESULTADOS_APOS_DIAS}}


@app.post("/limpeza", dependencies=[Depends(so_chave_principal)])
def limpeza_agora():
    """Roda a limpeza automática na hora (útil para testar a configuração)."""
    return limpar_antigos()


# ----------------------------------------------------------------- página de envio
PAGINA = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Enviar banco para migração</title>
<style>
body{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 16px;color:#1d2433}
h1{font-size:22px}label{display:block;margin:14px 0 4px;font-weight:600}
input[type=text],input[type=password]{width:100%;padding:8px;border:1px solid #c8ccd4;border-radius:6px}
button{margin-top:16px;padding:10px 18px;border:0;border-radius:6px;background:#2756d6;color:#fff;font-weight:600;cursor:pointer}
progress{width:100%;height:14px;margin-top:12px}.ok{background:#eaf6ee;border:1px solid #9bd3ad;padding:12px;border-radius:6px;margin-top:14px}
.erro{background:#fdecec;border:1px solid #f0a3a3;padding:12px;border-radius:6px;margin-top:14px}
code{background:#f1f3f7;padding:2px 6px;border-radius:4px;font-size:15px}table{border-collapse:collapse;width:100%;margin-top:10px;font-size:14px}
td,th{border-bottom:1px solid #e3e6ec;padding:6px;text-align:left}
</style></head><body>
<h1>Enviar banco do cliente para migração</h1>
<p>Aceita <b>.FDB</b>, <b>.GDB</b>, <b>.FBK</b> ou um <b>.ZIP</b> contendo um deles. A versão do Firebird é detectada sozinha.</p>
<label>Chave de acesso</label><input id="tk" type="password" placeholder="X-API-Key">
<label>Descrição (cliente / sistema)</label><input id="ds" type="text" placeholder="Ex.: Mercado Silva - Gdoor">
<label>Arquivo</label><input id="ar" type="file" accept=".fdb,.gdb,.fbk,.gbk,.zip">
<button onclick="enviar()">Enviar</button><progress id="pg" value="0" max="100" hidden></progress>
<div id="res"></div><h2 style="font-size:18px;margin-top:32px">Bancos disponíveis</h2><div id="lista">Informe a chave para listar.</div>
<script>
const tk=document.getElementById('tk');try{tk.value=localStorage.getItem('tk')||''}catch(e){}
tk.onchange=()=>{try{localStorage.setItem('tk',tk.value)}catch(e){};listar()};
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function listar(){if(!tk.value)return;const r=await fetch('bancos',{headers:{'X-API-Key':tk.value}});
 if(!r.ok){document.getElementById('lista').textContent='Chave inválida.';return}
 const d=(await r.json()).bancos;document.getElementById('lista').innerHTML=d.length?'<table><tr><th>ID</th><th>Descrição</th><th>Arquivo</th><th>Motor</th><th>MB</th></tr>'+
 d.map(b=>`<tr><td><code>${esc(b.id)}</code></td><td>${esc(b.descricao)}</td><td>${esc(b.arquivo_original)}</td><td>${esc(b.motor)}</td><td>${esc(b.tamanho_mb)}</td></tr>`).join('')+'</table>':'Nenhum banco enviado.'}
function enviar(){const f=document.getElementById('ar').files[0];if(!f)return alert('Escolha o arquivo');
 const fd=new FormData();fd.append('arquivo',f);const x=new XMLHttpRequest();
 x.open('POST','bancos?descricao='+encodeURIComponent(document.getElementById('ds').value));x.setRequestHeader('X-API-Key',tk.value);
 const pg=document.getElementById('pg');pg.hidden=false;x.upload.onprogress=e=>{if(e.lengthComputable)pg.value=e.loaded/e.total*100};
 document.getElementById('res').innerHTML='';
 x.onload=()=>{pg.hidden=true;let d={};try{d=JSON.parse(x.responseText)}catch(e){}
  document.getElementById('res').innerHTML=x.status==200?`<div class="ok">Banco pronto! ID: <code>${esc(d.id)}</code> &middot; Firebird ${d.motor=='fb25'?'2.x':'3.0'} (ODS ${esc(d.ods)}) &middot; ${esc(d.tamanho_mb)} MB<br>Use este ID no formulário de migração do n8n.</div>`
  :`<div class="erro">Erro ${x.status}: ${esc(d.detail||x.responseText)}</div>`;listar()};
 x.onerror=()=>{pg.hidden=true;document.getElementById('res').innerHTML='<div class="erro">Falha de conexão no envio.</div>'};x.send(fd)}
listar();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def pagina():
    return PAGINA
