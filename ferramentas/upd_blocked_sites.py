#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Criado com: nano ferramentas/upd_blocked_sites.py
"""
updBlockedSites — extração de domínios de ofícios judiciais (versão CI).

Porta do notebook updBlockedSites_8_8 para o GitHub Actions.

O script NÃO faz commit nem push. Ele altera os arquivos do repositório e
grava um relatório; o workflow abre um Pull Request com essas alterações.
O merge do PR é a revisão humana: substitui as flags REVISADO e DRY_RUN do
notebook, com registro de quem aprovou cada publicação.

Uso:
  python ferramentas/upd_blocked_sites.py --so-baixar            # etapa 1: Drive (precisa de GDRIVE_SA_JSON)
  python ferramentas/upd_blocked_sites.py --meta-drive ARQ.json  # etapa 2: processa (SEM a chave)
  python ferramentas/upd_blocked_sites.py                        # as duas juntas (uso local)
  python ferramentas/upd_blocked_sites.py --pasta-local X        # teste sem Drive

O repositório é PÚBLICO e alguns ofícios são sigilosos. Nenhuma saída
(log, resumo, PR, artifact, processados.json) leva nome de arquivo nem texto
de ofício: só o rótulo "drive:<ID>" (o link exige acesso à pasta) ou
"sha256:<prefixo>".

Código de saída: 0 = rodou (o veredito vai em gate=PASS|REVER|FAIL),
                 1 = erro fatal (credencial, ambiente, repositório).

VERSÕES DO SCRIPT (não confundir com o arquivo 'version', que é o serial da LISTA)
  3.1.0  2026-12-10  Versão do script no log, no relatório e no PR; o workflow
                     declara a versão que espera e a execução falha se o
                     arquivo no repositório for outro (evita colar versão velha).
  3.0.0  2026-12-10  Nenhum nome de arquivo em saída pública (rótulo drive:/sha256:);
                     download do Drive em passo separado, parse sem a chave;
                     opção anonimizar_historico; allowlist de arquivos no publicar.
  2.0.0  2026-12-09  Trecho do texto dos ofícios removido do relatório/PR (repo
                     público); artifact com lista fechada de arquivos.
  1.0.0  2026-12-09  Porta do notebook updBlockedSites_8_8 para GitHub Actions:
                     PR como revisão humana, Drive por md5/ID, ofícios homônimos,
                     planilha nativa do Google, correção do warn() da Célula 3.5.
"""
__version__ = "3.1.0"   # atualizar junto com o cabeçalho acima e com o workflow

import argparse
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import urllib.request
import warnings
from collections import Counter, defaultdict
from datetime import datetime

# ─────────────────── CONFIGURAÇÃO ───────────────────
# Mesmos valores do notebook. Os que podem variar por execução vêm do
# ambiente para o workflow ajustar sem editar código.
OPERADOR        = os.environ.get("OPERADOR") or os.environ.get("GITHUB_ACTOR") or "local"
COLAPSAR_WWW    = False      # False = fiel ao ofício
# "or" e não default do get(): o Actions passa variável não definida como
# string vazia, e o default do get() só vale para variável ausente.
OCR_MODO        = os.environ.get("OCR_MODO") or "auto"   # auto | agressivo
OCR_DPI         = int(os.environ.get("OCR_DPI") or "450")
LIMIAR_PERDAS   = 20         # perdas reais aceitáveis sem investigação
LIMIAR_VARIACAO = 2.0        # variação % do banco que pede revisão
FOLDER_ID       = os.environ.get("GDRIVE_FOLDER_ID") or "1RDlMmhYIN2SUIj7ip-aCyj__5pqHWHOf"
# ────────────────────────────────────────────────────

warnings.simplefilter("ignore")
logging.getLogger("pdfminer").setLevel(logging.ERROR)

NO_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


# ══════════════════════════ saída no console ══════════════════════════
class C:
    R = "\033[0m"; B = "\033[1m"; D = "\033[2m"
    VD = "\033[92m"; AM = "\033[93m"; VM = "\033[91m"; AZ = "\033[96m"

W = 74
def titulo(t, cor=C.AZ): print(f"\n{cor}{'━'*W}\n  {C.B}{t}{C.R}\n{cor}{'━'*W}{C.R}", flush=True)
def secao(t):            print(f"\n{C.D}{'─'*W}{C.R}\n  {C.B}{t}{C.R}", flush=True)
def ok(t):               print(f"  {C.VD}✓{C.R} {t}", flush=True)
def info(t):             print(f"  {C.D}·{C.R} {t}", flush=True)
def alerta(t):           print(f"  {C.AM}▲{C.R} {t}", flush=True)
def erro(t):             print(f"  {C.VM}✗{C.R} {t}", flush=True)
def kv(k, v, cor=""):    print(f"  {C.D}{str(k):.<38}{C.R} {cor}{v}{C.R}", flush=True)
def num(n):              return f"{n:,}".replace(",", ".")

def falhar(msg, acao=""):
    # A anotação ::error:: aparece no topo da execução no GitHub, sem
    # precisar abrir o log inteiro para achar o motivo.
    if NO_ACTIONS:
        print(f"::error::{msg}" + (f" → {acao}" if acao else ""), flush=True)
    print(f"\n{C.VM}{'═'*W}\n  ✗ {msg}\n" + (f"  {C.D}→ {acao}{C.R}\n" if acao else "")
          + f"{C.VM}{'═'*W}{C.R}", flush=True)
    sys.exit(1)


# ══════════════════════════ relatório markdown ══════════════════════════
# Vai para o resumo da execução e para o corpo do PR: é o que o revisor lê.
MD = []
def md(linha=""):
    MD.append(linha)


# ══════════════════════════ git ══════════════════════════
REPO_PATH = "."

def git(*args):
    """Executa git no repo. Retorna (returncode, stdout, stderr)."""
    r = subprocess.run(["git", *args], cwd=REPO_PATH, capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


# ══════════════════════════ capacidades ══════════════════════════
try:
    import pymupdf as fitz
except ImportError:
    import fitz  # PyMuPDF (API antiga)

try:
    import camelot
    CAMELOT_OK, _cam_err = True, ""
except Exception as e:
    CAMELOT_OK, _cam_err = False, type(e).__name__

try:
    import pytesseract
    from PIL import Image
    OCR_OK, _ocr_err = bool(pytesseract.get_tesseract_version()), ""
except Exception as e:
    OCR_OK, _ocr_err = False, type(e).__name__

import pandas as pd


# ══════════════════════════ listas e validação (Célula 3) ══════════════════════════
_SEEDS = {
"ignore-institucionais.txt": """# Órgãos e tribunais citados no corpo dos ofícios.
# Match exato + toda a árvore de subdomínios. Uma entrada por linha.
gov.br
jus.br
mp.br
leg.br
def.br
anatel.gov.br
pje.cloud
pje.jus.br
ov.br
""",
"ignore-legitimos.txt": """# Sites legítimos citados nos ofícios como referência, prova ou fundamento.
# Nunca são alvo de bloqueio. Match exato + toda a árvore de subdomínios.

# --- Buscadores e plataformas ---
google.com
youtube.com
facebook.com
instagram.com
whatsapp.com
yahoo.com
x.com
twitter.com
www.tiktok.com
tiktok.com
t.co
t.me
forms.gle

# --- Imprensa (citada como prova em decisões) ---
globo.com
cnnbrasil.com.br
uol.com.br
folha.uol.com.br
estadao.com.br
metropoles.com
r7.com
terra.com.br

# --- Setor ---
abta.org.br
""",
"ignore-ruido.txt": """# Fragmentos e leituras corrompidas de OCR, confirmados manualmente
# contra o PDF original. Nao sao dominios reais - nunca devem ser bloqueados.
# Formato:  entrada | motivo

edia.ne           | fragmento de fapopedia.net
us.br             | fragmento
www-xpics.me      | OCR trocou ponto por hifen; correto e xpics.me
llonsprovedor.com | OCR trocou i por l; correto e lionsprovedor.com
""",
"desbloqueados.txt": """# Domínios com ordem judicial de DESBLOQUEIO.
# São removidos do banco a cada execução e nunca readmitidos.
# Formato:  dominio | ofício | data
#
# ATENÇÃO: preencha a partir dos ofícios de desbloqueio que você tem em mãos.
# A antiga lista DOMINIOS_IGNORADOS_IPTV NÃO foi migrada automaticamente
# porque a procedência de cada entrada não está confirmada.
""",
}

# Editores e chats auto-linkam domínios: 'www.x.com' vira
# '[www.x.com](https://www.x.com)'. Uma lista de exclusão não pode falhar
# por formatação do editor.
_RE_MD_LINK = re.compile(r'^\[([^\]]+)\]\([^)]*\)\s*$')

def _limpar_entrada(txt):
    """Extrai o domínio de: puro, [md](link), http://url/path, *.wildcard."""
    txt = str(txt).strip()
    _m = _RE_MD_LINK.match(txt)
    if _m:
        txt = _m.group(1).strip()
    txt = re.sub(r'^https?://', '', txt, flags=re.I)
    txt = txt.split('/')[0].split('?')[0]
    return txt.lower().lstrip('*.').rstrip('.')

def carregar_lista(nome, com_metadados=False):
    """Lê 'dominio' ou 'dominio | ofício | data'. Ignora comentários e vazios."""
    caminho = os.path.join(REPO_PATH, nome)
    itens, meta = set(), {}
    with open(caminho, encoding="utf-8") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#"):
                continue
            partes = [p.strip() for p in linha.split("|")]
            d = _limpar_entrada(partes[0])
            if not d:
                continue
            itens.add(d)
            if com_metadados:
                meta[d] = " | ".join(partes[1:]) if len(partes) > 1 else "sem referência"
    return itens, meta

def _parse_seed(texto):
    itens = set()
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        d = _limpar_entrada(linha.split("|")[0])
        if d:
            itens.add(d)
    return itens

def carregar_lista_uniao(nome, com_metadados=False):
    """União do arquivo do repo com a semente; o que vem da semente é gravado."""
    p = os.path.join(REPO_PATH, nome)
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            f.write(_SEEDS[nome])
        alerta(f"{nome} criado com conteúdo inicial — revise e ajuste.")
    do_arquivo, meta = carregar_lista(nome, com_metadados=com_metadados)
    da_semente = _parse_seed(_SEEDS.get(nome, ""))
    novos = da_semente - do_arquivo
    if novos:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n# --- adicionados pela semente do script ---\n")
            f.write("\n".join(sorted(novos)) + "\n")
        alerta(f"{nome}: +{len(novos)} da semente "
               f"({', '.join(sorted(novos)[:5])}{'…' if len(novos) > 5 else ''})")
    return do_arquivo | da_semente, meta


IANA_URL = "https://data.iana.org/TLD/tlds-alpha-by-domain.txt"

def carregar_tlds():
    cache = os.path.join(REPO_PATH, "tlds.txt")
    try:
        with urllib.request.urlopen(IANA_URL, timeout=15) as r:
            t = {l.strip().lower() for l in r.read().decode().splitlines()
                 if l.strip() and not l.startswith("#")}
        if len(t) > 1000:
            with open(cache, "w", encoding="utf-8") as f:
                f.write("\n".join(sorted(t)) + "\n")
            return t, "IANA (online)"
    except Exception as e:
        alerta(f"IANA indisponível ({type(e).__name__}) — usando cache")
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            t = {l.strip().lower() for l in f if l.strip()}
        if len(t) > 1000:
            return t, "cache do repositório"
    return set(), "INDISPONÍVEL"


# Preenchidos em main(); avaliar_dominio() lê daqui.
INSTITUCIONAIS = LEGITIMOS = RUIDO_MANUAL = DESBLOQUEADOS = set()
DESBLOQ_META, TLDS_VALIDOS, ORIGEM_TLD = {}, set(), ""

# 'www' NUNCA entra: com COLAPSAR_WWW=False o 1º rótulo de 'www.exemplo.com'
# é 'www', o que descartaria todo domínio com www.
PALAVRAS_RUIDO = {"bloqueio", "bloqueios", "bloqueados", "bloqueadas",
                  "para", "novos", "novas", "http", "https"}

RE_DOMINIO_VALIDO = re.compile(
    r"^(?=.{4,253}$)"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"\.(?:xn--[a-z0-9-]{2,59}|[a-z]{2,24})$")

# 'm.' jamais entra: é host distinto, não alias do apex.
PREFIXOS_HOST = ("www.", "www2.", "www3.") if COLAPSAR_WWW else ()
MAX_ROTULO, MAX_NOME = 63, 253

def _rotulo_ok(r):
    if not r or len(r) > MAX_ROTULO:
        return False
    if r.startswith("xn--"):
        resto = r[4:]
        if not resto or resto.startswith("-") or resto.endswith("-") or "--" in resto:
            return False
        return resto[0].isalnum()
    return bool(re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", r))

def _estrutura_ok(d):
    if len(d) > MAX_NOME:
        return False
    return all(_rotulo_ok(r) for r in d.split("."))

def _na_lista(d, lista):
    partes = d.split(".")
    return any(".".join(partes[i:]) in lista for i in range(len(partes)))

def avaliar_dominio(bruto):
    """Retorna (canonico|None, motivo). Fonte única para validação e auditoria."""
    d = str(bruto).strip().lower().rstrip(".")
    reescrito = False
    for p in PREFIXOS_HOST:
        if d.startswith(p):
            d = d[len(p):]; reescrito = True; break

    if not d or "." not in d:                 return None, "formato inválido"
    if not RE_DOMINIO_VALIDO.match(d):        return None, "formato inválido"
    if not _estrutura_ok(d):                  return None, "rótulo/punycode inválido"

    tld = d.rsplit(".", 1)[1]
    if TLDS_VALIDOS and tld not in TLDS_VALIDOS:
        return None, f"TLD inexistente (.{tld})"

    if d.split(".", 1)[0] in PALAVRAS_RUIDO:  return None, "palavra-ruído"
    if _na_lista(d, RUIDO_MANUAL):            return None, "ruído/OCR confirmado"
    if _na_lista(d, DESBLOQUEADOS):           return None, "ordem de desbloqueio"
    if _na_lista(d, INSTITUCIONAIS):          return None, "institucional"
    if _na_lista(d, LEGITIMOS):               return None, "site legítimo"
    return d, ("reescrito (prefixo)" if reescrito else "ok")


# ══════════════════════════ extração (Célula 4) ══════════════════════════
# 'xn--…' vem primeiro na alternativa: TLD IDN tem dígito e hífen.
REGEX_DOMINIO = re.compile(
    r"(?<![@\w.-])(?:[a-zA-Z0-9-]+\.)+"
    r"(?:xn--[a-zA-Z0-9-]{2,59}|[a-zA-Z]{2,24})\b")

# Só o termo inequívoco; 'cessação', 'revogar' etc. são boilerplate jurídico.
PADROES_DESBLOQUEIO = re.compile(r"\bdesbloque\w+", re.IGNORECASE)
RE_COL_DESBLOQ = re.compile(r"desbloque|liberaç|liberar|revoga", re.IGNORECASE)
COLUNAS_IGNORADAS = []

def _coletar(texto, destino):
    for m in REGEX_DOMINIO.finditer(texto.lower()):
        d, _ = avaliar_dominio(m.group(0))
        if d:
            destino.add(d)

def extrair_de_planilha(caminho, nome_exibicao):
    res = {"status": "ok", "dominios": set(), "ocr_paginas": [],
           "ocr_dominios": set(), "erro": None, "sinal_desbloqueio": None}
    ext = os.path.splitext(caminho)[1].lower()
    engine = "odf" if ext == ".ods" else None
    try:
        abas = pd.read_excel(caminho, sheet_name=None, engine=engine,
                             header=None, dtype=str)
    except Exception as e:
        res["status"] = "erro"
        res["erro"] = f"planilha: {type(e).__name__}: {e}"
        return res

    for nome_aba, df in abas.items():
        if df.empty:
            continue
        cabec = [str(x) if x is not None else "" for x in df.iloc[0].tolist()]
        cols_pular = {i for i, h in enumerate(cabec) if RE_COL_DESBLOQ.search(h)}
        for i in cols_pular:
            # Nome da aba fica de fora: é texto do ofício e pode identificar o caso.
            COLUNAS_IGNORADAS.append((nome_exibicao, cabec[i][:60]))
        for ci in range(df.shape[1]):
            if ci in cols_pular:
                continue
            for v in df.iloc[:, ci].dropna():
                _coletar(str(v), res["dominios"])
        if res["sinal_desbloqueio"] is None:
            _txt = " ".join(str(x) for x in df.head(30).fillna("").values.ravel())
            _m = PADROES_DESBLOQUEIO.search(_txt)
            if _m:
                _i, _f = max(0, _m.start() - 100), min(len(_txt), _m.end() + 100)
                res["sinal_desbloqueio"] = " ".join(_txt[_i:_f].split())

    if not res["dominios"]:
        res["status"] = "vazio"
    return res

def extrair_dominios(caminho, nome_exibicao):
    if caminho.lower().endswith(('.xlsx', '.ods', '.xls')):
        return extrair_de_planilha(caminho, nome_exibicao)

    res = {"status": "ok", "dominios": set(), "ocr_paginas": [],
           "ocr_dominios": set(), "erro": None, "sinal_desbloqueio": None}
    try:
        doc = fitz.open(caminho)
    except Exception as e:
        res["status"] = "erro"; res["erro"] = f"abertura: {e}"
        return res

    def _ocr(page):
        pix = page.get_pixmap(dpi=OCR_DPI)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return pytesseract.image_to_string(img, lang="por+eng")

    texto_total, texto_full, tem_imagem = [], "", False
    try:
        for i, page in enumerate(doc, 1):
            txt = page.get_text("text")
            if page.get_images():
                tem_imagem = True
            precisa_ocr = len(txt.strip()) < 20 or (OCR_MODO == "agressivo" and page.get_images())
            if precisa_ocr:
                # OCR de PDF grande demora; sem saída o log parece travado.
                if i % 10 == 0:
                    print(f"      {C.D}OCR… pág {i}/{len(doc)}{C.R}", flush=True)
                txt_ocr = _ocr(page)
                _coletar(txt_ocr, res["ocr_dominios"])
                res["ocr_paginas"].append(i)
                txt = txt + "\n" + txt_ocr
            texto_total.append(txt)

        texto_full = "\n".join(texto_total)
        _coletar(texto_full, res["dominios"])

        # PDF com imagem que não rendeu domínio = corpo escaneado sob camada
        # fina de texto (rodapé SEI, carimbo de assinatura).
        if tem_imagem and not res["dominios"] and not res["ocr_paginas"]:
            for i, page in enumerate(doc, 1):
                if i % 10 == 0:
                    print(f"      {C.D}OCR(2ª passada)… pág {i}/{len(doc)}{C.R}", flush=True)
                t = _ocr(page)
                _coletar(t, res["ocr_dominios"])
                texto_total.append(t)
                res["ocr_paginas"].append(i)
            texto_full = "\n".join(texto_total)
            _coletar(texto_full, res["dominios"])
    except Exception as e:
        res["erro"] = f"leitura/OCR: {e}"
        texto_full = texto_full or "\n".join(texto_total)
    finally:
        doc.close()

    res["dominios"] |= res["ocr_dominios"]

    # Menção a desbloqueio é AVISO, não veto: pular um ofício de bloqueio por
    # engano é falha silenciosa e permanente.
    _m = PADROES_DESBLOQUEIO.search(texto_full)
    if _m:
        _i, _f = max(0, _m.start() - 100), min(len(texto_full), _m.end() + 100)
        res["sinal_desbloqueio"] = " ".join(texto_full[_i:_f].split())

    try:
        for table in camelot.read_pdf(caminho, pages='all', flavor='lattice',
                                      suppress_stdout=True):
            for row in table.df.values:
                for cell in row:
                    for palavra in re.split(r'\s+', str(cell)):
                        _coletar(palavra.strip(".,:;/'\"()[]{}"), res["dominios"])
    except Exception as e:
        res["erro"] = (res["erro"] or "") + f" camelot: {type(e).__name__}"

    if not res["dominios"] and res["status"] == "ok":
        res["status"] = "vazio"
    return res


# ══════════════════════════ persistência (Célula 5) ══════════════════════════
def load_domains_from_file(p):
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip()]

def save_domains_to_file(p, domains):
    with open(p, "a", encoding="utf-8") as f:
        for d in sorted(domains):
            f.write(d + "\n")

def sha256(caminho, chunk=1 << 20):
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()

def carregar_manifesto(p):
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return {}

def salvar_manifesto(p, m):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")

def rotulo_manifesto(sha, r):
    """Rótulo público de uma entrada do manifesto, mesmo as antigas que ainda
    guardam o nome do arquivo: o nome nunca sai daqui."""
    return f"drive:{r['drive_id']}" if r.get("drive_id") else f"sha256:{sha[:12]}"

def origem_do_dominio(alvo, manifesto):
    for h, r in manifesto.items():
        if alvo in r.get("dominios", []):
            return f"{rotulo_manifesto(h, r)} · {r['data']} · {r['operador']}"
    return "sem registro (anterior ao manifesto)"

def load_version_from_file(p):
    try:
        with open(p, encoding="utf-8") as f:
            return f.readline().strip()
    except Exception:
        return None

def save_new_version(p, v):
    with open(p, "w", encoding="utf-8") as f:
        f.write(v + "\n")

def generate_new_version(old):
    hoje = datetime.now().strftime("%Y%m%d")
    if old and old[:8] == hoje and old[8:].isdigit():
        return f"{hoje}{str(int(old[8:]) + 1).zfill(2)}"
    return f"{hoje}01"


# ══════════════════════════ fonte: Google Drive (Célula 2) ══════════════════════════
MIME_GSHEET = "application/vnd.google-apps.spreadsheet"
MIME_XLSX   = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MIMES_ACEITOS = {
    "application/pdf",
    MIME_XLSX,                                         # .xlsx
    "application/vnd.oasis.opendocument.spreadsheet",  # .ods
    "application/vnd.ms-excel",                        # .xls
    MIME_GSHEET,                                       # planilha nativa do Google
}

EXT_POR_MIME = {
    "application/pdf": ".pdf",
    MIME_XLSX: ".xlsx",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.ms-excel": ".xls",
    MIME_GSHEET: ".xlsx",                              # exportada como .xlsx
}

def _nome_local(f):
    # Só o ID do Drive, sem o nome original: mensagens de erro do PyMuPDF e
    # do pandas trazem o caminho do arquivo, e o log é público. O ID também
    # resolve os homônimos que o notebook descartava em silêncio.
    return f"{f['id']}{EXT_POR_MIME[f['mimeType']]}"

def baixar_do_drive(destino_dir, manifesto):
    """Baixa só o que o manifesto não conhece. Retorna (meta, ja_processados)."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    sa_raw = os.environ.get("GDRIVE_SA_JSON", "").strip()
    if not sa_raw:
        falhar("Secret GDRIVE_SA_JSON vazio ou ausente.",
               "Settings → Secrets and variables → Actions → GDRIVE_SA_JSON")
    try:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(sa_raw), scopes=["https://www.googleapis.com/auth/drive.readonly"])
    except Exception as e:
        falhar(f"JSON da conta de serviço inválido: {type(e).__name__}",
               "Recopie o arquivo .json inteiro, do '{' ao '}', para o Secret.")
    svc = build("drive", "v3", credentials=creds, cache_discovery=False)

    q_mimes = " or ".join(f"mimeType='{m}'" for m in sorted(MIMES_ACEITOS))
    arquivos, token = [], None
    try:
        while True:
            r = svc.files().list(
                q=f"'{FOLDER_ID}' in parents and trashed=false and ({q_mimes})",
                fields="nextPageToken, files(id,name,mimeType,md5Checksum,modifiedTime)",
                pageSize=1000, pageToken=token,
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute()
            arquivos.extend(r.get("files", []))
            token = r.get("nextPageToken")
            if not token:
                break
    except Exception as e:
        falhar(f"Falha ao listar a pasta: {e}",
               "Confirme que a pasta OFICIOS está compartilhada com o e-mail da "
               "conta de serviço (Leitor) e que a Drive API está ativada.")
    if not arquivos:
        falhar("Nenhum arquivo encontrado na pasta.",
               "Verifique GDRIVE_FOLDER_ID e o compartilhamento com a conta de serviço.")
    kv("Arquivos na pasta", len(arquivos), C.VD)

    # Identidade do arquivo no Drive, para não rebaixar a pasta inteira a
    # cada execução no runner efêmero:
    #   - arquivo comum: md5 que o próprio Drive calcula;
    #   - planilha nativa: não tem md5, e a exportação gera bytes diferentes
    #     a cada vez (o sha256 nunca bate). Usa ID + data de modificação.
    conhecidos = ({r.get("drive_md5") for r in manifesto.values()}
                  | {r.get("drive_rev") for r in manifesto.values()}) - {None}

    meta, ja_processados, baixados = {}, 0, 0
    for f in arquivos:
        md5 = f.get("md5Checksum")
        rev = None if md5 else f"{f['id']}@{f.get('modifiedTime')}"
        if (md5 or rev) in conhecidos:
            ja_processados += 1
            continue
        nome = _nome_local(f)
        meta[nome] = {"id": f["id"], "md5": md5, "rev": rev}   # sem o nome, de propósito
        destino = os.path.join(destino_dir, nome)
        if os.path.exists(destino):
            continue
        if f["mimeType"] == MIME_GSHEET:
            req = svc.files().export_media(fileId=f["id"], mimeType=MIME_XLSX)
        else:
            req = svc.files().get_media(fileId=f["id"], supportsAllDrives=True)
        try:
            with open(destino, "wb") as fh:
                dl = MediaIoBaseDownload(fh, req)
                done = False
                while not done:
                    _, done = dl.next_chunk()
            baixados += 1
            if baixados % 10 == 0:
                info(f"baixados {baixados}…")
        except Exception as e:
            # Um arquivo problemático não derruba a execução; fica fora do
            # manifesto e é tentado de novo na próxima rodada.
            if os.path.exists(destino):
                os.remove(destino)
            meta.pop(nome, None)
            alerta(f"falha ao baixar drive:{f['id']}: {type(e).__name__}")

    kv("Já processados (ID no Drive)", ja_processados, C.D)
    kv("Baixados agora", baixados)
    return meta, ja_processados


# ══════════════════════════ execução ══════════════════════════
def _ref(rotulo, drive_id):
    """Rótulo do ofício + link do Drive. O link só abre para quem tem acesso
    à pasta OFICIOS; o nome do arquivo aparece lá, não aqui."""
    if drive_id:
        return f"`{rotulo}` ([abrir no Drive](https://drive.google.com/file/d/{drive_id}/view))"
    return f"`{rotulo}`"


def main():
    global REPO_PATH, INSTITUCIONAIS, LEGITIMOS, RUIDO_MANUAL, DESBLOQUEADOS
    global DESBLOQ_META, TLDS_VALIDOS, ORIGEM_TLD

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=f"upd_blocked_sites {__version__}")
    ap.add_argument("--repo", default=".", help="raiz do repositório (padrão: .)")
    ap.add_argument("--pasta-local", help="lê ofícios desta pasta em vez do Drive (teste)")
    ap.add_argument("--so-baixar", action="store_true",
                    help="etapa 1: só baixa do Drive e grava drive_meta.json; não abre nenhum PDF")
    ap.add_argument("--meta-drive", help="etapa 2: usa os downloads da etapa 1, sem acessar o Drive")
    ap.add_argument("--anonimizar-historico", action="store_true",
                    default=os.environ.get("ANONIMIZAR_HISTORICO") == "true",
                    help="troca o nome de arquivo das entradas antigas do manifesto pelo rótulo")
    ap.add_argument("--trabalho", default=os.path.join(
        os.environ.get("RUNNER_TEMP", "/tmp"), "updblocked"),
        help="pasta de trabalho FORA do repo (downloads e relatório)")
    args = ap.parse_args()

    titulo(f"updBlockedSites · script v{__version__}")
    # O workflow declara a versão que espera. Se o arquivo no repositório for
    # outro (versão antiga colada por engano), para aqui, antes de tocar em
    # Drive ou dados — foi o que aconteceu na troca da v1 para a v2.
    esperada = os.environ.get("VERSAO_SCRIPT_ESPERADA")
    if esperada and esperada != __version__:
        falhar(f"Script no repositório é v{__version__}, o workflow espera v{esperada}.",
               "Atualize ferramentas/upd_blocked_sites.py e o workflow juntos, da mesma versão.")

    REPO_PATH = os.path.abspath(args.repo)
    trabalho  = os.path.abspath(args.trabalho)
    # Downloads dentro do repo entrariam no 'git add -A' do workflow e
    # publicariam os ofícios. A pasta de trabalho precisa ficar fora.
    if trabalho == REPO_PATH or trabalho.startswith(REPO_PATH + os.sep):
        falhar("--trabalho não pode ficar dentro do repositório.")
    dir_oficios = args.pasta_local or os.path.join(trabalho, "oficios")
    os.makedirs(dir_oficios, exist_ok=True)
    os.makedirs(trabalho, exist_ok=True)

    file_domain  = os.path.join(REPO_PATH, "Websites_for_block")
    file_version = os.path.join(REPO_PATH, "version")
    manifesto_p  = os.path.join(REPO_PATH, "processados.json")
    meta_p       = os.path.join(trabalho, "drive_meta.json")

    # Etapa 1 roda num passo separado, o ÚNICO com a chave do Drive. Ela não
    # abre nenhum PDF: um arquivo malicioso que explore o parser, na etapa 2,
    # não encontra a chave no ambiente.
    if args.so_baixar:
        titulo("DOWNLOAD DO DRIVE")
        meta, ja = baixar_do_drive(dir_oficios, carregar_manifesto(manifesto_p))
        with open(meta_p, "w", encoding="utf-8") as f:
            json.dump({"meta": meta, "ja_processados": ja}, f)
        ok(f"Etapa 1 concluída · {len(meta)} arquivo(s) novo(s)")
        return 0
    if args.meta_drive and os.environ.get("GDRIVE_SA_JSON"):
        falhar("GDRIVE_SA_JSON presente na etapa de processamento.",
               "A chave deve existir só no passo --so-baixar do workflow.")

    # ── Ambiente ──
    titulo("AMBIENTE")
    kv("PyMuPDF (texto)", "ativo", C.VD)
    kv("Camelot (tabelas)", "ativo" if CAMELOT_OK else f"INATIVO ({_cam_err})",
       C.VD if CAMELOT_OK else C.VM)
    kv("Tesseract (OCR)", "ativo" if OCR_OK else f"INATIVO ({_ocr_err})",
       C.VD if OCR_OK else C.VM)
    # No notebook a falta de OCR era só um alerta. Aqui o ambiente é
    # controlado pelo workflow: se faltar, o runner está quebrado, e seguir
    # daria ZERO domínio nos escaneados sem ninguém perceber.
    if not OCR_OK:
        falhar("Tesseract indisponível.", "Confira o passo de apt no workflow.")
    if not CAMELOT_OK:
        falhar("Camelot indisponível.", "Confira o requirements.txt.")
    if not os.path.isdir(os.path.join(REPO_PATH, ".git")):
        falhar(f"{REPO_PATH} não é um repositório git.")
    kv("Script", f"v{__version__}")
    kv("Operador", OPERADOR)
    kv("Modo OCR", f"{OCR_MODO} @ {OCR_DPI}dpi")
    kv("Repositório", REPO_PATH)

    # ── Listas ──
    titulo("LISTAS DE REFERÊNCIA")
    INSTITUCIONAIS, _          = carregar_lista_uniao("ignore-institucionais.txt")
    LEGITIMOS, _               = carregar_lista_uniao("ignore-legitimos.txt")
    RUIDO_MANUAL, _            = carregar_lista_uniao("ignore-ruido.txt")
    DESBLOQUEADOS, DESBLOQ_META = carregar_lista_uniao("desbloqueados.txt", com_metadados=True)
    kv("Institucionais", len(INSTITUCIONAIS))
    kv("Legítimos", len(LEGITIMOS))
    kv("Ruído/OCR", len(RUIDO_MANUAL))
    kv("Desbloqueados", len(DESBLOQUEADOS), C.AM if DESBLOQUEADOS else C.D)
    TLDS_VALIDOS, ORIGEM_TLD = carregar_tlds()
    kv("TLDs válidos", f"{num(len(TLDS_VALIDOS))} · {ORIGEM_TLD}",
       C.VD if len(TLDS_VALIDOS) > 1000 else C.VM)

    # ── Limpeza do banco pelas listas (Célula 3.5) ──
    titulo("LIMPEZA DO BANCO PELAS LISTAS")
    if not os.path.exists(file_domain):
        # Era warn() no notebook — função inexistente, NameError aqui.
        alerta("Websites_for_block ainda não existe — pulando (será criado adiante).")
    else:
        orig = load_domains_from_file(file_domain)
        limpo, removidos_lista = [], defaultdict(list)
        for d in orig:
            canon, motivo = avaliar_dominio(d)
            if canon is None and motivo in ("site legítimo", "institucional",
                                            "ordem de desbloqueio", "ruído/OCR confirmado"):
                removidos_lista[motivo].append(d)
            else:
                limpo.append(d)
        total_rem = sum(len(v) for v in removidos_lista.values())
        if total_rem:
            with open(file_domain, "w", encoding="utf-8") as f:
                f.write("\n".join(sorted(set(limpo))) + "\n")
            kv("Removidos do banco", total_rem, C.VD)
            for mot, itens in sorted(removidos_lista.items(), key=lambda x: -len(x[1])):
                print(f"\n  {C.B}[{len(itens)}]{C.R} {mot}")
                for x in itens[:15]:
                    ok(x)
                if len(itens) > 15:
                    info(f"… +{len(itens)-15}")
        else:
            info("Nenhum domínio das listas presente no banco — nada a remover.")

    # ── Fonte dos ofícios ──
    titulo("FONTE DOS OFÍCIOS")
    manifesto = carregar_manifesto(manifesto_p)
    if args.anonimizar_historico:
        # Decisão do operador (input do workflow): apaga o nome das entradas
        # antigas no arquivo ATUAL. O histórico do git e os forks continuam
        # com os nomes; isto só impede que a exposição continue.
        n_anon = 0
        for h, r in manifesto.items():
            rot = rotulo_manifesto(h, r)
            if r.get("arquivo") != rot:
                r["arquivo"] = rot; n_anon += 1
        alerta(f"Histórico anonimizado: {n_anon} nome(s) substituído(s) por rótulo")
    if args.pasta_local:
        info(f"Modo local: {dir_oficios} (Drive ignorado)")
        drive_meta, ja_processados = {}, 0
    elif args.meta_drive:
        with open(args.meta_drive, encoding="utf-8") as f:
            _m = json.load(f)
        drive_meta, ja_processados = _m["meta"], _m["ja_processados"]
        kv("Já processados (ID no Drive)", ja_processados, C.D)
        kv("Novos para avaliar", len(drive_meta))
    else:
        drive_meta, ja_processados = baixar_do_drive(dir_oficios, manifesto)

    exts_ok = ('.pdf', '.xlsx', '.ods', '.xls')
    arquivos = [f.name for f in sorted(
        (f for f in os.scandir(dir_oficios)
         if f.is_file() and f.name.lower().endswith(exts_ok)),
        key=lambda f: f.stat().st_mtime, reverse=True)]
    kv("Arquivos para avaliar", len(arquivos), C.VD if arquivos else C.D)
    # Sem arquivo novo é normal (tudo já processado): a limpeza e a auditoria
    # continuam valendo. Só é erro se a pasta inteira veio vazia.
    if not arquivos and not ja_processados:
        falhar("Nenhum arquivo disponível após o download.")
    elif not arquivos:
        info("Nenhum ofício novo — segue para consolidação e auditoria.")

    # ── Processamento (Célula 6) ──
    titulo("PROCESSAMENTO DOS OFÍCIOS")
    total_novos = 0
    oficios_desbloqueio, sem_dominio, erros_extracao = [], [], []
    via_ocr = []
    pulados = lidos = 0

    for arq in arquivos:
        caminho = os.path.join(dir_oficios, arq)
        dmeta   = drive_meta.get(arq, {})
        digest  = sha256(caminho)
        # Rótulo público: nunca o nome do arquivo (o repositório é público).
        exibir  = f"drive:{dmeta['id']}" if dmeta.get("id") else f"sha256:{digest[:12]}"

        if digest in manifesto:
            # Entradas anteriores à migração não têm a identidade do Drive:
            # preenche para que a próxima rodada nem baixe o arquivo.
            if dmeta.get("md5") and not manifesto[digest].get("drive_md5"):
                manifesto[digest]["drive_md5"] = dmeta["md5"]
                manifesto[digest]["drive_id"]  = dmeta["id"]
            pulados += 1
            continue

        lidos += 1
        print(f"\n  {C.B}{exibir}{C.R}", flush=True)
        r = extrair_dominios(caminho, exibir)

        did = dmeta.get("id")
        if r["erro"]:
            erros_extracao.append((exibir, did, r["erro"]))
        # O trecho do ofício ao redor de "desbloqueio" fica só aqui dentro:
        # o repositório é público, e alguns ofícios são sigilosos. Para o
        # relatório vai apenas o nome e o link do Drive (que exige acesso).
        if r["sinal_desbloqueio"]:
            oficios_desbloqueio.append((exibir, did))
            alerta("menciona desbloqueio — processado assim mesmo, confira no PR")
        if r["status"] == "erro":
            erro(f"falha na leitura: {r['erro']}")
            continue
        if r["status"] == "vazio":
            sem_dominio.append((exibir, did))
            alerta("nenhum domínio extraído")
            continue
        if r["ocr_paginas"]:
            # Lista, não dict por nome: ofícios homônimos se sobrescreveriam.
            via_ocr.append({"nome": exibir, "id": did, "paginas": r["ocr_paginas"],
                            "dominios": sorted(r["ocr_dominios"])})
            info(f"OCR nas páginas {r['ocr_paginas']}")

        existentes = set(load_domains_from_file(file_domain))
        novos = r["dominios"] - existentes
        if novos:
            save_domains_to_file(file_domain, novos)
            total_novos += len(novos)
            ok(f"{len(r['dominios'])} detectado(s) · {C.VD}{len(novos)} novo(s){C.R}")
            for d in sorted(novos)[:6]:
                print(f"      {C.D}+ {d}{C.R}")
            if len(novos) > 6:
                print(f"      {C.D}… +{len(novos)-6}{C.R}")
        else:
            info(f"{len(r['dominios'])} detectado(s) · nenhum inédito")

        manifesto[digest] = {
            "arquivo":   exibir,
            "data":      datetime.now().isoformat(timespec="seconds"),
            "operador":  OPERADOR,
            "ocr":       bool(r["ocr_paginas"]),
            "dominios":  sorted(novos),
            "drive_id":  dmeta.get("id"),
            "drive_md5": dmeta.get("md5"),
            "drive_rev": dmeta.get("rev"),
        }

    salvar_manifesto(manifesto_p, manifesto)

    titulo("RESUMO DA EXTRAÇÃO")
    kv("Ofícios lidos", lidos)
    kv("Já processados (pulados)", pulados + ja_processados, C.D)
    kv("Domínios novos", total_novos, C.VD if total_novos else C.D)
    kv("Mencionam desbloqueio", len(oficios_desbloqueio))
    kv("Sem domínio", len(sem_dominio))
    kv("Com OCR", len(via_ocr))
    kv("Erros de extração", len(erros_extracao), C.VM if erros_extracao else C.D)
    for n, _did, e in erros_extracao:
        erro(f"{n} {C.D}→ {e}{C.R}")

    # ── Consolidação (Célula 7) ──
    titulo("CONSOLIDAÇÃO DO BANCO")
    if not os.path.exists(file_domain) or not os.path.exists(file_version):
        falhar("Websites_for_block ou version não encontrado no repositório.")

    orig = load_domains_from_file(file_domain)
    canonicos, descartes = set(), defaultdict(list)
    for d in orig:
        c, motivo = avaliar_dominio(d)
        if c:
            canonicos.add(c)
        else:
            descartes[motivo].append(d)

    antes_n, depois_n = len(orig), len(canonicos)
    delta = depois_n - antes_n
    dups  = antes_n - sum(len(v) for v in descartes.values()) - depois_n
    with open(file_domain, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(canonicos)) + "\n")
    removed_count = antes_n - depois_n

    kv("Entradas antes", num(antes_n))
    kv("Entradas depois", num(depois_n))
    kv("Duplicatas eliminadas", num(dups), C.D)
    for m, itens in sorted(descartes.items(), key=lambda x: -len(x[1])):
        print(f"  {C.D}{len(itens):5d}{C.R}  {m}")

    # Variação medida contra o HEAD (o que está publicado), não contra o
    # arquivo intermediário: senão a limpeza da Célula 3.5 some da conta.
    _, head_blob, _ = git("show", "HEAD:Websites_for_block")
    antes  = {l.strip().lower() for l in head_blob.splitlines() if l.strip()}
    depois = set(load_domains_from_file(file_domain))
    pct = abs(len(depois) - len(antes)) / max(len(antes), 1) * 100
    kv("Variação vs publicado", f"{pct:.2f}%", C.VD if pct <= LIMIAR_VARIACAO else C.AM)

    desbl = descartes.get("ordem de desbloqueio", [])

    old_version = load_version_from_file(file_version)
    new_version = generate_new_version(old_version)
    _, diff_d, _ = git("diff", "--stat", "HEAD", "--", "Websites_for_block")
    if total_novos or removed_count or diff_d.strip():
        save_new_version(file_version, new_version)
        kv("Versão", f"{old_version} → {new_version}", C.VD)
    else:
        new_version = old_version
        info("Websites_for_block inalterado — versão mantida")

    # ── Auditoria do diff (Célula 8) ──
    titulo("AUDITORIA DO DIFF")
    removidos   = sorted(antes - depois)
    adicionados = sorted(depois - antes)
    reescritos  = [d for d in removidos if avaliar_dominio(d)[0] is not None]
    perdas      = [d for d in removidos if avaliar_dominio(d)[0] is None]

    # TLD inválido que é prefixo de um TLD real = truncado por quebra de linha
    # (.inf←.info). Só quando a rejeição FOI por TLD, senão '.com' (prefixo
    # de '.company') marcaria domínios válidos.
    truncados = [d for d in perdas
                 if avaliar_dominio(d)[1].startswith("TLD inexistente")
                 and (_t := d.rsplit(".", 1)[-1])
                 and any(v.startswith(_t) and v != _t for v in TLDS_VALIDOS)]
    st = set(truncados)
    perdas_efetivas = [d for d in perdas if d not in st]
    sem_completo = [d for d in truncados
                    if not any(x.startswith(d) and x != d for x in depois)]
    grupos = defaultdict(list)
    for d in perdas_efetivas:
        grupos[avaliar_dominio(d)[1]].append(d)

    kv("Adicionados", num(len(adicionados)), C.VD)
    kv("Removidos", num(len(removidos)))
    kv("  ├ reescritos (não é perda)", num(len(reescritos)), C.D)
    kv("  ├ truncados por quebra de linha", num(len(truncados)))
    kv("  └ perdas reais", num(len(perdas_efetivas)),
       C.VM if len(perdas_efetivas) > LIMIAR_PERDAS else C.VD)

    zipmov = [d for d in perdas_efetivas if d.endswith((".zip", ".mov"))]
    mdot   = [d for d in reescritos if d.startswith("m.")]

    # ── Gate ──
    # REVISADO/DRY_RUN do notebook não existem mais: o PR é a revisão. Itens
    # que antes só imprimiam alerta (erros, variação, colunas puladas) agora
    # entram no gate para aparecerem no PR.
    checks = [
        ("TLDs carregados de fonte autoritativa",
         "PASS" if len(TLDS_VALIDOS) > 1000 else "FAIL", f"origem: {ORIGEM_TLD}"),
        ("Nenhum .zip/.mov descartado (regressão)",
         "PASS" if not zipmov else "FAIL", ", ".join(zipmov[:5])),
        ("Nenhum host 'm.' colapsado",
         "PASS" if not mdot else "FAIL", ", ".join(mdot[:5])),
        ("Fidelidade ao ofício (www. preservado)",
         "PASS" if not COLAPSAR_WWW else "REVER", "COLAPSAR_WWW=True amplia o escopo"),
        (f"Perdas reais ≤ {LIMIAR_PERDAS}",
         "PASS" if len(perdas_efetivas) <= LIMIAR_PERDAS else "FAIL",
         f"{len(perdas_efetivas)} perdas"),
        (f"Variação do banco ≤ {LIMIAR_VARIACAO}%",
         "PASS" if pct <= LIMIAR_VARIACAO else "REVER", f"{pct:.2f}%"),
        ("Truncados têm forma completa no banco",
         "PASS" if not sem_completo else "REVER", f"{len(sem_completo)} parciais"),
        ("Ofícios que mencionam desbloqueio conferidos",
         "PASS" if not oficios_desbloqueio else "REVER", f"{len(oficios_desbloqueio)} ofício(s)"),
        ("Domínios via OCR conferidos",
         "PASS" if not via_ocr else "REVER", f"{len(via_ocr)} ofício(s)"),
        ("Todos os ofícios geraram domínio",
         "PASS" if not sem_dominio else "REVER", f"{len(sem_dominio)} sem resultado"),
        ("Colunas de planilha ignoradas conferidas",
         "PASS" if not COLUNAS_IGNORADAS else "REVER", f"{len(COLUNAS_IGNORADAS)} coluna(s)"),
        ("Sem erros de extração",
         "PASS" if not erros_extracao else "REVER", f"{len(erros_extracao)} ofício(s)"),
    ]
    titulo("GATE", C.D)
    for desc, stt, det in checks:
        cor = {"PASS": C.VD, "FAIL": C.VM, "REVER": C.AM}[stt]
        print(f"  [{cor}{stt:>5}{C.R}] {desc}" + (f"  {C.D}└─ {det}{C.R}" if stt != "PASS" and det else ""))
    if any(c[1] == "FAIL" for c in checks):
        gate = "FAIL"
    elif any(c[1] == "REVER" for c in checks):
        gate = "REVER"
    else:
        gate = "PASS"
    cor = {"PASS": C.VD, "REVER": C.AM, "FAIL": C.VM}[gate]
    print(f"\n{cor}{'═'*W}\n  {C.B}GATE: {gate}{C.R}\n{cor}{'═'*W}{C.R}", flush=True)

    rc, status_out, status_err = git("status", "--porcelain")
    if rc != 0:
        falhar(f"git status falhou: {status_err}")
    mudou = bool(status_out)

    # ── Relatório ──
    icone = {"PASS": "✅", "REVER": "⚠️", "FAIL": "⛔"}
    md(f"## {icone[gate]} Atualização da lista de bloqueio — gate **{gate}**")
    md()
    md("| Item | Valor |")
    md("|---|---|")
    md(f"| Versão | `{old_version}` → `{new_version}` |")
    md(f"| Ofícios lidos | {lidos} |")
    md(f"| Já processados | {pulados + ja_processados} |")
    md(f"| Domínios adicionados | {num(len(adicionados))} |")
    md(f"| Domínios removidos | {num(len(removidos))} (reescritos {len(reescritos)}, "
       f"truncados {len(truncados)}, perdas reais {len(perdas_efetivas)}) |")
    md(f"| Total publicado após merge | {num(len(depois))} |")
    md(f"| Variação | {pct:.2f}% |")
    md(f"| TLDs | {num(len(TLDS_VALIDOS))} · {ORIGEM_TLD} |")
    md(f"| Disparado por | {OPERADOR} |")
    md(f"| Script | `upd_blocked_sites v{__version__}` |")
    md()
    md("### Verificações")
    md("| | Verificação | Detalhe |")
    md("|---|---|---|")
    for desc, stt, det in checks:
        md(f"| {icone[stt]} {stt} | {desc} | "
           f"{det if stt != 'PASS' else ''} |")
    md()

    rever = [c for c in checks if c[1] == "REVER"]
    if rever:
        md("### Para conferir antes do merge")
        for desc, _, _ in rever:
            md(f"- [ ] {desc}")
        md()
    if oficios_desbloqueio:
        md("<details><summary>Ofícios que mencionam desbloqueio</summary>\n")
        md("Foram processados como bloqueio. Se algum for ordem de desbloqueio, "
           "**não faça o merge**: liste os domínios em `desbloqueados.txt` na `main` "
           "e rode o workflow de novo — este PR é recriado sem eles.\n")
        md("O trecho do ofício não é reproduzido aqui (repositório público). "
           "Abra pelo link do Drive.\n")
        for n, did in oficios_desbloqueio:
            md(f"- {_ref(n, did)}")
        md("\n</details>\n")
    if via_ocr:
        md("<details><summary>Domínios lidos por OCR (confira contra o PDF: rn/m, l/1, 0/O)</summary>\n")
        for d in via_ocr:
            md(f"- {_ref(d['nome'], d['id'])} — pág. {d['paginas']}: "
               + ", ".join(f"`{x}`" for x in d["dominios"]))
        md("\n</details>\n")
    if sem_dominio:
        md("<details><summary>Ofícios sem nenhum domínio</summary>\n")
        md("Não entram no manifesto: serão relidos na próxima execução.\n")
        for n, did in sem_dominio:
            md(f"- {_ref(n, did)}")
        md("\n</details>\n")
    if COLUNAS_IGNORADAS:
        md("<details><summary>Colunas de planilha ignoradas (cabeçalho de desbloqueio)</summary>\n")
        for a, col in COLUNAS_IGNORADAS:
            md(f"- `{a}` → `{col}`")
        md("\n</details>\n")
    if erros_extracao:
        md("<details><summary>Erros de extração</summary>\n")
        for n, did, e in erros_extracao:
            md(f"- {_ref(n, did)}: `{e[:200]}`")
        md("\n</details>\n")
    if desbl:
        md("### Removidos por ordem de desbloqueio")
        for d in desbl:
            ref = next((DESBLOQ_META[b] for b in DESBLOQUEADOS
                        if d == b or d.endswith("." + b)), "sem referência")
            md(f"- `{d}` ← {ref}")
        md()
    if perdas_efetivas:
        md("<details><summary>Perdas reais por motivo</summary>\n")
        for m, itens in sorted(grupos.items(), key=lambda x: -len(x[1])):
            md(f"- **{m}** ({len(itens)}): " + ", ".join(f"`{x}`" for x in itens[:30])
               + (" …" if len(itens) > 30 else ""))
        md("\n</details>\n")
    if sem_completo:
        md("<details><summary>Truncados sem forma completa no banco</summary>\n")
        md(", ".join(f"`{x}`" for x in sem_completo[:100]))
        md("\n</details>\n")
    if adicionados:
        md(f"<details><summary>Adicionados ({num(len(adicionados))})</summary>\n")
        for d in adicionados[:300]:
            md(f"- `{d}` ← {origem_do_dominio(d, manifesto)}")
        if len(adicionados) > 300:
            md(f"- … +{len(adicionados)-300} (lista completa no artifact `relatorio`)")
        md("\n</details>\n")

    relatorio = "\n".join(MD) + "\n"
    with open(os.path.join(trabalho, "relatorio.md"), "w", encoding="utf-8") as f:
        f.write(relatorio)
    with open(os.path.join(trabalho, "adicionados.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(adicionados) + ("\n" if adicionados else ""))
    with open(os.path.join(trabalho, "removidos.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(removidos) + ("\n" if removidos else ""))

    # Corpo do PR tem limite de 65.536 caracteres; o relatório inteiro fica
    # no artifact e no resumo da execução.
    rodape = ("\n---\n*Branch recriada a cada execução: não faça commits nela. "
              "Correções de lista vão na `main`, depois rode o workflow de novo.*\n")
    corpo_pr = relatorio
    if len(corpo_pr) > 60000:
        corpo_pr = corpo_pr[:60000] + "\n\n… *(truncado — relatório completo no artifact)*\n"
    with open(os.path.join(trabalho, "relatorio_pr.md"), "w", encoding="utf-8") as f:
        f.write(corpo_pr + rodape)

    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(relatorio)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"script={__version__}\n")
            f.write(f"gate={gate}\nmudou={'true' if mudou else 'false'}\n"
                    f"versao={new_version}\nlidos={lidos}\n"
                    f"adicionados={len(adicionados)}\nremovidos={len(removidos)}\n")

    titulo("RESUMO DA EXECUÇÃO")
    kv("Gate", gate, cor)
    kv("Alterações no repositório", "sim" if mudou else "não")
    kv("Versão", new_version)
    kv("Relatório", os.path.join(trabalho, "relatorio.md"))
    return 0



if __name__ == "__main__":
    sys.exit(main())
