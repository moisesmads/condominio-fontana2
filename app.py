import streamlit as st

# Tem de ser o primeiro comando Streamlit
st.set_page_config(
    page_title="Gestão Condomínio José Fontana N.º 2",
    page_icon="🏢",
    layout="wide"
)

import pandas as pd
import json
import os
import hashlib
import hmac
import io
import re
import shutil
import zipfile
import time
import secrets as pysecrets
import base64
from datetime import datetime
from urllib.parse import quote

import requests
import fitz
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.platypus import Image as RLImage
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import cm

# --- Ficheiros e pastas de persistência ---
FILE_MOVIMENTOS = "movimentos_banco.csv"
FILE_GASTOS = "gastos_faturas.csv"
FILE_ACTAS = "actas.json"
FILE_CONTACTOS = "contactos.json"
FILE_AUDIT = "auditoria.json"
DATA_FILES = [FILE_CONTACTOS, FILE_MOVIMENTOS, FILE_GASTOS, FILE_ACTAS, FILE_AUDIT]
DIR_ANEXOS = "faturas_anexas"
DIR_ACTAS = "actas_anexas"
DIR_BACKUPS = "backups"
DIR_FIRMAS = "firmas"
PWD_DEFAULT = "fontana2"
SYNC_TTL = 60  # segundos entre sincronizações com o GitHub
ADMIN_FRACAO = "Administração do Condomínio"
COLS_REC = ["Reconciliado", "Fracção Associada", "Mes_Ano_Quota", "Fatura_Despesa_ID", "Administrador Validador"]


# =====================================================================
# SINCRONIZAÇÃO COM GITHUB (repositório de DADOS, de preferência privado)
# =====================================================================
def _gh_cfg():
    try:
        cfg = st.secrets["github"]
        repo = cfg.get("repo")
        token = cfg.get("token")
        branch = cfg.get("branch", "main")
        if repo and token and "SEU_USUARIO" not in repo:
            return repo, token, branch
    except Exception:
        pass
    return None, None, "main"


def _gh_headers(token, raw=False):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
    }


def gh_ativo():
    return _gh_cfg()[0] is not None


def gh_download(path):
    """Descarrega um ficheiro do repositório. Devolve True se descarregou."""
    repo, token, branch = _gh_cfg()
    if not repo:
        return False
    url = f"https://api.github.com/repos/{repo}/contents/{quote(path)}?ref={branch}"
    try:
        r = requests.get(url, headers=_gh_headers(token, raw=True), timeout=20)
        if r.status_code == 200:
            pasta = os.path.dirname(path)
            if pasta:
                os.makedirs(pasta, exist_ok=True)
            with open(path, "wb") as f:
                f.write(r.content)
            return True
    except Exception as e:
        print(f"Erro ao descarregar {path}: {e}")
    return False


def gh_upload(path, msg):
    """Envia um ficheiro. Devolve True/False, ou None se a sincronização estiver desligada."""
    repo, token, branch = _gh_cfg()
    if not repo:
        return None
    url = f"https://api.github.com/repos/{repo}/contents/{quote(path)}"
    try:
        sha = ""
        r = requests.get(f"{url}?ref={branch}", headers=_gh_headers(token), timeout=20)
        if r.status_code == 200:
            sha = r.json().get("sha", "")
        with open(path, "rb") as f:
            content = base64.b64encode(f.read()).decode("utf-8")
        data = {"message": msg, "content": content, "branch": branch}
        if sha:
            data["sha"] = sha
        r = requests.put(url, headers=_gh_headers(token), json=data, timeout=30)
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"Erro ao enviar {path}: {e}")
        return False


@st.cache_resource
def _sync_state():
    return {"last": 0.0, "pendentes": set()}


def publicar(path, msg):
    estado = _sync_state()
    ok = gh_upload(path, msg)
    if ok is False:
        estado["pendentes"].add(path)
        st.toast(f"⚠️ Não foi possível sincronizar '{path}' com o GitHub. Será tentado de novo.")
    elif ok:
        estado["pendentes"].discard(path)


def sincronizar_dados(force=False):
    estado = _sync_state()
    if not gh_ativo():
        return
    for p in list(estado["pendentes"]):
        if os.path.exists(p) and gh_upload(p, f"Sincronização pendente: {p}"):
            estado["pendentes"].discard(p)
    if force or time.time() - estado["last"] > SYNC_TTL:
        for f in DATA_FILES:
            if f not in estado["pendentes"]:
                gh_download(f)
        estado["last"] = time.time()


def garantir_local(path):
    """Garante que um anexo existe localmente (descarrega do GitHub se faltar)."""
    if path and not os.path.exists(path):
        gh_download(path)
    return bool(path) and os.path.exists(path)


# =====================================================================
# PALAVRAS-PASSE
# =====================================================================
def hash_pwd(pwd):
    salt = pysecrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2${salt}${h}"


def pwd_e_hash(guardada):
    return isinstance(guardada, str) and guardada.startswith("pbkdf2$")


def verificar_pwd(pwd, guardada):
    guardada = guardada or PWD_DEFAULT
    if pwd_e_hash(guardada):
        try:
            _, salt, h = guardada.split("$")
            calc = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()
            return hmac.compare_digest(calc, h)
        except Exception:
            return False
    return hmac.compare_digest(str(pwd), str(guardada))


def admin_secrets():
    try:
        a = st.secrets["admin"]
        return str(a["email"]).strip().lower(), str(a["password"])
    except Exception:
        return None, None


# =====================================================================
# AUDITORIA
# =====================================================================
def carregar_logs():
    if os.path.exists(FILE_AUDIT):
        try:
            with open(FILE_AUDIT, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def registrar_acao(acao, detalhes):
    logs = carregar_logs()
    logs.append({
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "utilizador": st.session_state.get('user_email') or 'Sistema',
        "acao": acao,
        "detalhes": detalhes
    })
    logs = logs[-1000:]
    with open(FILE_AUDIT, "w", encoding="utf-8") as f:
        json.dump(logs, f, ensure_ascii=False, indent=4)
    publicar(FILE_AUDIT, f"Auditoria: {acao}")


# =====================================================================
# BACKUPS
# =====================================================================
def _escrever_zip(zipf):
    for f in DATA_FILES:
        if os.path.exists(f):
            zipf.write(f, arcname=f)
    for pasta in [DIR_ANEXOS, DIR_ACTAS, DIR_FIRMAS]:
        if os.path.exists(pasta):
            for root, _, files in os.walk(pasta):
                for file in files:
                    caminho = os.path.join(root, file)
                    zipf.write(caminho, arcname=os.path.relpath(caminho, "."))


def gerar_backup_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zipf:
        _escrever_zip(zipf)
    buffer.seek(0)
    return buffer


def backup_automatico():
    os.makedirs(DIR_BACKUPS, exist_ok=True)
    nome = os.path.join(DIR_BACKUPS, f"backup_automatico_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip")
    try:
        with zipfile.ZipFile(nome, 'w', zipfile.ZIP_DEFLATED) as zipf:
            _escrever_zip(zipf)
        existentes = sorted(
            [os.path.join(DIR_BACKUPS, f) for f in os.listdir(DIR_BACKUPS)
             if f.startswith("backup_automatico_") and f.endswith('.zip')],
            key=os.path.getmtime, reverse=True)
        for velho in existentes[5:]:
            try:
                os.remove(velho)
            except Exception as e:
                print(f"Erro ao remover backup antigo {velho}: {e}")
    except Exception as e:
        print(f"Erro no backup automático: {e}")


def verificar_backup_diario():
    os.makedirs(DIR_BACKUPS, exist_ok=True)
    hoje = datetime.now().strftime("%Y%m%d")
    if not any(f.startswith(f"backup_automatico_{hoje}") for f in os.listdir(DIR_BACKUPS)):
        backup_automatico()


def restaurar_backup_zip(uploaded_file):
    extract_dir = "temp_restore"
    try:
        with zipfile.ZipFile(uploaded_file, 'r') as zip_ref:
            os.makedirs(extract_dir, exist_ok=True)
            zip_ref.extractall(extract_dir)
        relatorio = []

        p = os.path.join(extract_dir, FILE_CONTACTOS)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                backup_c = json.load(f)
            atual_c = carregar_contactos()
            n = 0
            for fracao, info in backup_c.items():
                if fracao not in atual_c:
                    atual_c[fracao] = info
                    n += 1
            salvar_contactos(atual_c)
            relatorio.append(f"👥 Contactos: {n} fracções novas integradas.")

        p = os.path.join(extract_dir, FILE_MOVIMENTOS)
        if os.path.exists(p):
            atual = carregar_movimentos()
            antes = len(atual)
            bk = _normalizar_movimentos(pd.read_csv(p, dtype=str))
            final = _consolidar(pd.concat([atual, bk], ignore_index=True))
            salvar_movimentos(final)
            relatorio.append(f"🏦 Movimentos Bancários: {len(final) - antes} novos movimentos adicionados.")

        p = os.path.join(extract_dir, FILE_GASTOS)
        if os.path.exists(p):
            bk = pd.read_csv(p, dtype={'Hash_Movimento': str, 'ID': str})
            atual = carregar_gastos()
            if "ID" in bk.columns and "ID" in atual.columns:
                novos = bk[~bk["ID"].isin(set(atual["ID"].dropna()))]
            else:
                novos = bk
            salvar_gastos(pd.concat([atual, novos], ignore_index=True))
            relatorio.append(f"🧾 Gastos/Faturas: {len(novos)} faturas integradas.")

        p = os.path.join(extract_dir, FILE_ACTAS)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                backup_a = json.load(f)
            atual_a = carregar_actas()
            ids = {a.get("id") for a in atual_a}
            n = 0
            for acta in backup_a:
                if acta.get("id") not in ids:
                    atual_a.append(acta)
                    n += 1
            salvar_actas(atual_a)
            relatorio.append(f"📝 Actas: {n} novas actas adicionadas.")

        for folder in [DIR_ANEXOS, DIR_ACTAS, DIR_FIRMAS]:
            src = os.path.join(extract_dir, folder)
            if os.path.exists(src):
                os.makedirs(folder, exist_ok=True)
                n = 0
                for root, _, files in os.walk(src):
                    for file in files:
                        dest = os.path.join(folder, file)
                        if not os.path.exists(dest):
                            shutil.copyfile(os.path.join(root, file), dest)
                            publicar(dest, f"Restauro de anexo {file}")
                            n += 1
                relatorio.append(f"📁 Pasta '{folder}': {n} ficheiros em falta repostos.")
        return True, relatorio
    except Exception as e:
        return False, [f"Erro ao processar o backup: {e}"]
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)


# =====================================================================
# DADOS
# =====================================================================
def salvar_contactos(contactos):
    with open(FILE_CONTACTOS, "w", encoding="utf-8") as f:
        json.dump(contactos, f, ensure_ascii=False, indent=4)
    publicar(FILE_CONTACTOS, "Actualização de contactos")


def carregar_contactos():
    if os.path.exists(FILE_CONTACTOS):
        try:
            with open(FILE_CONTACTOS, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    with open(FILE_CONTACTOS, "w", encoding="utf-8") as f:
        json.dump({}, f)
    return {}


EXPECTED_MOV_COLS = [
    "Data Mov", "Data Val", "Descrição", "Valor (€)", "Saldo (€)",
    "Reconciliado", "Fracção Associada", "Mes_Ano_Quota", "Fatura_Despesa_ID", "Hash_Movimento",
    "Administrador Validador"
]


def limpar_descricao(texto):
    """Remove lixo de OCR no início da descrição (ex.: '. ~~ ', '2 ', '= 23/08 ')."""
    t = re.sub(r'^[^A-Za-zÀ-ÿ]+', '', str(texto or '')).strip()
    t = re.sub(r'^(?:[A-Za-z]\W+)(?=[A-Z]{2})', '', t)  # ex.: '|» ' residual
    return t.rstrip(', ').strip()


def gerar_hash_movimento(data, descr, valor):
    return hashlib.md5(f"{data}_{descr}_{valor}".encode('utf-8')).hexdigest()


def _chave_mov(row):
    try:
        v = round(float(row['Valor (€)']), 2)
        s = round(float(row['Saldo (€)']), 2)
    except Exception:
        v, s = row['Valor (€)'], row['Saldo (€)']
    return (limpar_descricao(row['Descrição']), v, s)


def _normalizar_movimentos(df):
    df = df.loc[:, ~df.columns.duplicated()].copy()
    for col in EXPECTED_MOV_COLS:
        if col not in df.columns:
            df[col] = None
    df = df[EXPECTED_MOV_COLS]
    for c in ['Data Mov', 'Data Val']:
        if not pd.api.types.is_datetime64_any_dtype(df[c]):
            df[c] = pd.to_datetime(df[c], format='%d/%m/%Y', errors='coerce')
    for c in ['Valor (€)', 'Saldo (€)']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    for c in ['Descrição', 'Reconciliado', 'Fracção Associada', 'Mes_Ano_Quota',
              'Fatura_Despesa_ID', 'Hash_Movimento', 'Administrador Validador']:
        df[c] = df[c].astype(object).where(df[c].notna(), None)
        df[c] = df[c].apply(lambda x: None if x is None or str(x).strip() in ('', 'nan', 'None') else str(x))
    df['Descrição'] = df['Descrição'].apply(limpar_descricao)
    df['Reconciliado'] = df['Reconciliado'].fillna("Não")
    sem_hash = df['Hash_Movimento'].isna()
    if sem_hash.any():
        df.loc[sem_hash, 'Hash_Movimento'] = df[sem_hash].apply(
            lambda r: gerar_hash_movimento(
                r['Data Mov'].strftime('%d/%m/%Y') if pd.notnull(r['Data Mov']) else '',
                r['Descrição'], r['Valor (€)']), axis=1)
    return df


def _consolidar(df):
    """Remove movimentos duplicados (mesma descrição, valor e saldo), mantendo a linha com data
    e preservando a informação de reconciliação."""
    if df.empty:
        return df.reset_index(drop=True)
    df = df.reset_index(drop=True)
    chaves = df.apply(_chave_mov, axis=1)
    manter = []
    for _, idxs in chaves.groupby(chaves).groups.items():
        idxs = list(idxs)
        com_data = [i for i in idxs if pd.notnull(df.at[i, 'Data Mov'])]
        base = com_data[0] if com_data else idxs[0]
        if df.at[base, 'Reconciliado'] != "Sim":
            rec = [i for i in idxs if df.at[i, 'Reconciliado'] == "Sim"]
            if rec:
                for c in COLS_REC:
                    df.at[base, c] = df.at[rec[0], c]
        manter.append(base)
    df = df.loc[sorted(manter)]
    df = df.sort_values('Data Mov', ascending=False, na_position='last', kind='stable')
    return df.reset_index(drop=True)


def carregar_movimentos():
    if os.path.exists(FILE_MOVIMENTOS):
        try:
            df = pd.read_csv(FILE_MOVIMENTOS, dtype=str)
        except Exception:
            df = pd.DataFrame(columns=EXPECTED_MOV_COLS)
        return _consolidar(_normalizar_movimentos(df))
    return pd.DataFrame(columns=EXPECTED_MOV_COLS)


def salvar_movimentos(df):
    d = df.copy()
    d = d.loc[:, ~d.columns.duplicated()]
    for c in ['Data Mov', 'Data Val']:
        if c in d.columns and pd.api.types.is_datetime64_any_dtype(d[c]):
            d[c] = d[c].dt.strftime('%d/%m/%Y')
    d.to_csv(FILE_MOVIMENTOS, index=False)
    publicar(FILE_MOVIMENTOS, "Actualização de movimentos")


def saldo_atual(df):
    """Saldo após o último movimento (respeita a ordem real dentro do mesmo dia)."""
    d = df.dropna(subset=['Saldo (€)', 'Valor (€)'])
    if d.empty:
        return 0.0
    com_data = d.dropna(subset=['Data Mov'])
    if not com_data.empty:
        d = com_data[com_data['Data Mov'] == com_data['Data Mov'].max()]
    rows = list(d[['Valor (€)', 'Saldo (€)']].itertuples(index=False, name=None))
    for i, (_, s_i) in enumerate(rows):
        tem_seguinte = any(j != i and abs(s_i + v_j - s_j) < 0.005 for j, (v_j, s_j) in enumerate(rows))
        if not tem_seguinte:
            return float(s_i)
    return float(rows[0][1])


def carregar_gastos():
    cols = ["ID", "Data", "Fornecedor", "Descrição", "Valor (€)", "Categoria", "Nome_Ficheiro", "Hash_Movimento"]
    if os.path.exists(FILE_GASTOS):
        df = pd.read_csv(FILE_GASTOS, dtype={'Hash_Movimento': str, 'ID': str})
        if 'ID' not in df.columns and 'Fatura/Recibo' in df.columns:
            df['ID'] = df['Fatura/Recibo']
        for c in cols:
            if c not in df.columns:
                df[c] = None
        return df
    return pd.DataFrame(columns=cols)


def salvar_gastos(df):
    df.to_csv(FILE_GASTOS, index=False)
    publicar(FILE_GASTOS, "Actualização de gastos")


def carregar_actas():
    if os.path.exists(FILE_ACTAS):
        try:
            with open(FILE_ACTAS, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def salvar_actas(actas):
    with open(FILE_ACTAS, "w", encoding="utf-8") as f:
        json.dump(actas, f, ensure_ascii=False, indent=4)
    publicar(FILE_ACTAS, "Actualização de actas")


def _txt(x, default=""):
    return default if x is None or (isinstance(x, float) and pd.isna(x)) or str(x) in ("nan", "None") else str(x)


# =====================================================================
# EXTRATOS BPI
# =====================================================================
def extrair_texto_pdf(ficheiro_bytes):
    doc = fitz.open(stream=ficheiro_bytes, filetype="pdf")
    texto = "".join(p.get_text("text") for p in doc)
    if len(texto.strip()) < 50:
        try:
            import pytesseract
            texto = ""
            for pagina in doc:
                img = Image.open(io.BytesIO(pagina.get_pixmap().tobytes()))
                texto += pytesseract.image_to_string(img, lang='por')
        except Exception:
            pass
    return texto


def processar_extrato_bpi(texto):
    linhas = texto.split('\n')
    movimentos = []
    padrao_data = re.compile(r'^\d{2}/\d{2}/\d{4}$')
    i = 0
    while i < len(linhas):
        linha = linhas[i].strip()
        if padrao_data.match(linha):
            try:
                data_mov = linha
                prox_e_data = i + 1 < len(linhas) and padrao_data.match(linhas[i + 1].strip())
                data_val = linhas[i + 1].strip() if prox_e_data else data_mov
                idx_val = i + 1 if prox_e_data else i
                descr_linhas = []
                j = idx_val + 1
                while j < len(linhas):
                    l_test = linhas[j].strip()
                    if padrao_data.match(l_test):
                        break
                    try:
                        valor_num = float(l_test.replace('.', '').replace(',', '.'))
                        if descr_linhas:
                            j += 1
                            if j < len(linhas):
                                try:
                                    saldo_num = float(linhas[j].strip().replace('.', '').replace(',', '.'))
                                    descr = limpar_descricao(" ".join(descr_linhas))
                                    movimentos.append({
                                        "Data Mov": data_mov, "Data Val": data_val, "Descrição": descr,
                                        "Valor (€)": valor_num, "Saldo (€)": saldo_num,
                                        "Reconciliado": "Não", "Fracção Associada": "Não Identificada",
                                        "Mes_Ano_Quota": None, "Fatura_Despesa_ID": None,
                                        "Hash_Movimento": gerar_hash_movimento(data_mov, descr, valor_num),
                                        "Administrador Validador": None
                                    })
                                    i = j
                                    break
                                except ValueError:
                                    pass
                    except ValueError:
                        descr_linhas.append(l_test)
                    j += 1
            except Exception:
                pass
        i += 1
    return movimentos


# =====================================================================
# RECIBO PDF
# =====================================================================
def gerar_recibo_pdf(dados_recibo, info_admin, firma_path=None):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()
    story = []
    title_style = ParagraphStyle('CustomTitle', parent=styles['Title'], fontSize=18, leading=24,
                                 alignment=1, spaceAfter=10, textColor=colors.HexColor('#2c3e50'))
    subtitle_style = ParagraphStyle('CustomSubtitle', parent=styles['Normal'], fontSize=12, alignment=1,
                                    spaceAfter=25, textColor=colors.HexColor('#7f8c8d'))
    cell_style = ParagraphStyle('TableCell', parent=styles['Normal'], fontSize=10, leading=12,
                                textColor=colors.HexColor('#2c3e50'))
    cell_bold_style = ParagraphStyle('TableCellBold', parent=styles['Normal'], fontSize=10, leading=12,
                                     fontName='Helvetica-Bold', textColor=colors.HexColor('#2c3e50'))
    cell_header_style = ParagraphStyle('TableHeader', parent=styles['Normal'], fontSize=11, leading=13,
                                       fontName='Helvetica-Bold', textColor=colors.whitesmoke)
    estilo_tabela = TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#34495e')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BACKGROUND', (0, 1), (-1, -1), colors.HexColor('#ecf0f1')),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#bdc3c7')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ])
    story.append(Paragraph("CONDOMÍNIO PRACETA JOSÉ FONTANA N.º 2", title_style))
    story.append(Paragraph("PÓVOA DE SANTA IRIA", subtitle_style))
    story.append(Spacer(1, 15))
    dados_table = [
        [Paragraph('CONCEITO', cell_header_style), Paragraph('DETALHE', cell_header_style)],
        [Paragraph('N.º Recibo / Ref:', cell_bold_style), Paragraph(str(dados_recibo['ref_id']), cell_style)],
        [Paragraph('Data de Emissão:', cell_bold_style), Paragraph(str(dados_recibo['data_emissao']), cell_style)],
        [Paragraph('Fracção:', cell_bold_style), Paragraph(str(dados_recibo['fracao']), cell_style)],
        [Paragraph('Titular:', cell_bold_style), Paragraph(str(dados_recibo['titular']), cell_style)],
        [Paragraph('NIF:', cell_bold_style), Paragraph(str(dados_recibo['nif']), cell_style)],
    ]
    table = Table(dados_table, colWidths=[4.8 * cm, 10.2 * cm])
    table.setStyle(estilo_tabela)
    story.append(table)
    story.append(Spacer(1, 25))
    story.append(Paragraph("<b>DETALHES DO PAGAMENTO</b>", ParagraphStyle(
        'Section', fontSize=12, leading=16, textColor=colors.HexColor('#2c3e50'), alignment=1)))
    story.append(Spacer(1, 10))
    pagto_data = [
        [Paragraph('CONCEITO', cell_header_style), Paragraph('DETALHE', cell_header_style)],
        [Paragraph('Valor Recebido:', cell_bold_style), Paragraph(f"<b>{dados_recibo['valor']:.2f} €</b>", cell_style)],
        [Paragraph('Referente a:', cell_bold_style), Paragraph(str(dados_recibo['meses_pagos']), cell_style)],
        [Paragraph('Data da Transferência:', cell_bold_style), Paragraph(str(dados_recibo['data_processamento']), cell_style)],
        [Paragraph('Conta Bancária:', cell_bold_style), Paragraph(str(dados_recibo['conta_bancaria']), cell_style)],
    ]
    table2 = Table(pagto_data, colWidths=[4.8 * cm, 10.2 * cm])
    table2.setStyle(estilo_tabela)
    story.append(table2)
    story.append(Spacer(1, 35))
    story.append(Paragraph("<b>VALIDADO POR</b>", ParagraphStyle(
        'Section2', fontSize=12, leading=16, textColor=colors.HexColor('#2c3e50'), alignment=1)))
    story.append(Spacer(1, 10))
    if firma_path and os.path.exists(firma_path):
        try:
            story.append(RLImage(firma_path, width=4 * cm, height=2 * cm))
        except Exception as e:
            print(f"Erro ao incluir firma: {e}")
    story.append(Paragraph("_" * 44, ParagraphStyle('Firma', alignment=1, fontSize=10, textColor=colors.HexColor('#7f8c8d'))))
    story.append(Spacer(1, 5))
    story.append(Paragraph(f"<b>{info_admin['nome']}</b>", ParagraphStyle('AdminName', alignment=1, fontSize=11, textColor=colors.HexColor('#2c3e50'))))
    story.append(Paragraph(f"Cargo: {info_admin['cargo']}", ParagraphStyle('AdminCargo', alignment=1, fontSize=9, textColor=colors.HexColor('#7f8c8d'))))
    story.append(Spacer(1, 10))
    story.append(Paragraph("Depósito/Transferência Bancária Confirmada", ParagraphStyle(
        'Validation', alignment=1, fontSize=9, textColor=colors.HexColor('#27ae60'), fontName='Helvetica-Bold')))
    story.append(Spacer(1, 40))
    story.append(Paragraph("Obrigado pelo pagamento das quotas.", ParagraphStyle(
        'Footer', alignment=1, fontSize=9, textColor=colors.HexColor('#95a5a6'))))
    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


def obter_info_admin():
    user_email = (st.session_state.get('user_email') or '').lower()
    for fracao, info in contactos_db.items():
        if fracao != ADMIN_FRACAO and info.get('email', '').lower() == user_email \
                and info.get('perfil') in ['Administrador', 'Ambos']:
            return {'nome': info.get('nome', 'Administrador do Condomínio'), 'cargo': 'Administrador do Condomínio'}
    for fracao, info in contactos_db.items():
        if fracao != ADMIN_FRACAO and info.get('perfil') in ['Administrador', 'Ambos']:
            return {'nome': info.get('nome', 'Administrador do Condomínio'), 'cargo': 'Administrador do Condomínio'}
    return {'nome': 'Administrador do Condomínio', 'cargo': 'Administrador do Condomínio'}


def botao_download_anexo(pasta, nome, key):
    if not nome:
        return
    caminho = os.path.join(pasta, nome)
    if garantir_local(caminho):
        with open(caminho, "rb") as f:
            st.download_button(f"📥 Transferir Anexo ({nome})", data=f.read(), file_name=nome, key=key)
    else:
        st.caption(f"Anexo '{nome}' não encontrado.")


# =====================================================================
# ARRANQUE
# =====================================================================
sincronizar_dados()
verificar_backup_diario()
contactos_db = carregar_contactos()

for k, v in {'authenticated': False, 'user_email': None, 'user_role': None,
             'user_fracao': None, 'must_change': False, 'current_tab': "📊 O Meu Plano"}.items():
    st.session_state.setdefault(k, v)

# --- LOGIN ---
if not st.session_state['authenticated']:
    st.title("🏢 Gestão Condomínio José Fontana N.º 2")
    st.subheader("Portal de Acesso Autenticado")
    with st.form("login_form"):
        email_input = st.text_input("E-mail de Acesso")
        password_input = st.text_input("Palavra-passe", type="password")
        submit_button = st.form_submit_button("Iniciar Sessão", width="stretch")
        if submit_button:
            email_l = email_input.strip().lower()
            adm_email, adm_pwd = admin_secrets()
            if adm_email and email_l == adm_email and hmac.compare_digest(password_input, adm_pwd):
                st.session_state.update(authenticated=True, user_email=email_l, user_role="Administrador",
                                        user_fracao="Admin", must_change=False)
                registrar_acao("Login Administrador", "Acesso ao painel de administração.")
                st.rerun()
            else:
                sincronizar_dados(force=True)
                contactos_db = carregar_contactos()
                encontrado = next(((f, i) for f, i in contactos_db.items()
                                   if i.get('email', '').strip().lower() == email_l and email_l), None)
                if not encontrado:
                    st.error("Utilizador não encontrado no sistema.")
                else:
                    fracao, info = encontrado
                    guardada = info.get('password') or PWD_DEFAULT
                    if verificar_pwd(password_input, guardada):
                        # Palavras-passe antigas em texto simples: converter e obrigar a alterar
                        must = bool(info.get('must_change', False)) or not pwd_e_hash(guardada)
                        if not pwd_e_hash(guardada):
                            contactos_db[fracao]['password'] = hash_pwd(password_input)
                            contactos_db[fracao]['must_change'] = True
                            salvar_contactos(contactos_db)
                        st.session_state.update(authenticated=True, user_email=email_l,
                                                user_role=info.get('perfil', 'Morador'),
                                                user_fracao=fracao, must_change=must)
                        registrar_acao("Login Condómino", f"Acesso de {fracao} ({email_l}).")
                        st.rerun()
                    else:
                        st.error("Palavra-passe incorreta.")
    st.stop()

# --- ALTERAÇÃO OBRIGATÓRIA DE PASSWORD ---
if st.session_state.get('must_change', False):
    st.warning("⚠️ Por segurança, defina uma nova palavra-passe de acesso.")
    with st.form("form_alterar_pwd_obrigatorio"):
        nova_pwd = st.text_input("Nova Palavra-passe", type="password")
        confirma_pwd = st.text_input("Confirmar Nova Palavra-passe", type="password")
        if st.form_submit_button("Atualizar Palavra-passe"):
            if nova_pwd != confirma_pwd:
                st.error("As palavras-passe não coincidem.")
            elif len(nova_pwd) < 8 or nova_pwd == PWD_DEFAULT:
                st.error("A palavra-passe deve ter pelo menos 8 caracteres e ser diferente da inicial.")
            else:
                fracao = st.session_state['user_fracao']
                contactos_db[fracao]['password'] = hash_pwd(nova_pwd)
                contactos_db[fracao]['must_change'] = False
                salvar_contactos(contactos_db)
                registrar_acao("Alteração Obrigatória de Password", f"Utilizador {fracao} alterou a palavra-passe.")
                st.session_state['must_change'] = False
                st.success("Palavra-passe atualizada com sucesso!")
                st.rerun()
    st.stop()

# --- SIDEBAR ---
user_email = (st.session_state.get('user_email') or '').lower()
nome_exibido = next((i.get('nome', '') for i in contactos_db.values()
                     if i.get('email', '').lower() == user_email), "Administrador")
st.sidebar.title("🏢 Gestão Condomínio José Fontana N.º 2")
st.sidebar.markdown(f"### 👋 Olá, **{nome_exibido}**")
st.sidebar.markdown(f"📍 **Fracção:** {st.session_state['user_fracao']}")
st.sidebar.divider()

perfil_atual = st.session_state.get('user_role', '')
if perfil_atual == "Ambos":
    st.sidebar.markdown("### ⚙️ Modo de Vista")
    modo_vista = st.sidebar.radio("Modo:", ["Administrador", "Morador"], key="modo_vista_radio", horizontal=True)
else:
    modo_vista = perfil_atual

if modo_vista == "Administrador" and not gh_ativo():
    st.sidebar.warning("⚠️ Sincronização com GitHub desactivada (secrets em falta). "
                       "As alterações perdem-se quando a app reiniciar.")

if modo_vista == "Administrador":
    menu = st.sidebar.radio("Navegação", ["📊 Visão Geral", "🏦 Movimentos", "🧾 Gastos", "📝 Actas",
                                          "📇 Condóminos", "🛡️ Auditoria"], key="admin_menu_radio")
else:
    abas = ["📊 O Meu Plano", "🧾 Recibos", "📝 Actas"]
    if st.session_state['current_tab'] not in abas:
        st.session_state['current_tab'] = abas[0]
    st.markdown("---")
    for col, aba in zip(st.columns(len(abas)), abas):
        if col.button(aba, key=f"btn_{aba}", width="stretch",
                      type="primary" if st.session_state['current_tab'] == aba else "secondary"):
            st.session_state['current_tab'] = aba
            st.rerun()
    st.markdown("---")
    menu = st.session_state['current_tab']

df_movimentos = carregar_movimentos()
df_gastos = carregar_gastos()
actas_db = carregar_actas()
ANO = datetime.now().year

# =====================================================================
# VISTA ADMINISTRADOR
# =====================================================================
if modo_vista == "Administrador":
    if menu == "📊 Visão Geral":
        st.title("📊 Visão Geral & Alertas 🚀")
        datas = df_movimentos['Data Mov'].dropna() if not df_movimentos.empty else pd.Series(dtype='datetime64[ns]')
        if not datas.empty:
            data_max_mov = datas.max().strftime('%d/%m/%Y')
            periodo_str = f"Período: {datas.min().strftime('%d/%m/%Y')} até {data_max_mov}"
        else:
            periodo_str, data_max_mov = "Sem movimentos registados", "N/A"
        total_entradas = df_movimentos.loc[df_movimentos['Valor (€)'] > 0, 'Valor (€)'].sum() if not df_movimentos.empty else 0.0
        total_saidas = abs(df_movimentos.loc[df_movimentos['Valor (€)'] < 0, 'Valor (€)'].sum()) if not df_movimentos.empty else 0.0
        c1, c2, c3 = st.columns(3)
        c1.metric("Saldo Bancário Actual", f"{saldo_atual(df_movimentos):.2f} €", delta=f"Ref. a {data_max_mov}", delta_color="off")
        c2.metric("Total Entradas (Créditos)", f"{total_entradas:.2f} €", delta=periodo_str, delta_color="off")
        c3.metric("Total Saídas (Débitos)", f"{total_saidas:.2f} €", delta=periodo_str, delta_color="off")
        st.divider()
        st.subheader("🚨 Alertas de Conformidade e Faturas em Falta")
        despesas_totais = df_movimentos[df_movimentos['Valor (€)'] < 0] if not df_movimentos.empty else pd.DataFrame()
        despesas_conciliadas = despesas_totais[despesas_totais['Reconciliado'] == "Sim"] if not despesas_totais.empty else pd.DataFrame()

        def exige_fatura(row):
            desc = str(row.get('Descrição', '')).lower()
            if str(row.get('Fracção Associada', '')) == ADMIN_FRACAO:
                if any(t in desc for t in ["imposto de selo", "manutencao de conta", "comissao"]):
                    return False
            return True

        if not despesas_conciliadas.empty:
            precisam = despesas_conciliadas[despesas_conciliadas.apply(exige_fatura, axis=1)]
            despesas_sem_fatura = precisam[precisam['Fatura_Despesa_ID'].isna()]
        else:
            despesas_sem_fatura = pd.DataFrame()
        if len(despesas_totais) == 0:
            st.info("Ainda não existem despesas (saídas) registadas no extrato.")
        elif len(despesas_conciliadas) == 0:
            st.warning(f"⚠️ Existem **{len(despesas_totais)}** despesas registadas, mas nenhuma foi marcada como conciliada.")
        elif not despesas_sem_fatura.empty:
            st.error(f"⚠️ Existem **{len(despesas_sem_fatura)}** despesas conciliadas que exigem fatura e estão sem comprovativo!")
            st.dataframe(despesas_sem_fatura[['Data Mov', 'Descrição', 'Valor (€)']], width="stretch")
        else:
            st.success("✅ Todas as despesas conciliadas que exigem fatura possuem comprovativo associado.")
        pendentes = df_movimentos[df_movimentos['Reconciliado'] != "Sim"] if not df_movimentos.empty else pd.DataFrame()
        if not pendentes.empty:
            st.info(f"⏳ Existem **{len(pendentes)}** movimentos por reconciliar.")

    elif menu == "🏦 Movimentos":
        st.title("🏦 Gestão de Movimentos Bancários 🏦")
        uploaded_pdfs = st.file_uploader("Selecione os ficheiros PDF do extrato bancário BPI (pode escolher vários)",
                                         type=["pdf"], accept_multiple_files=True)
        if uploaded_pdfs:
            st.info(f"Selecionou {len(uploaded_pdfs)} ficheiro(s). Prima o botão abaixo para processar todos.")
            if st.button("Processar Todos os Extratos PDF"):
                progress_bar = st.progress(0)
                logs_proc = []
                total_novos = 0
                for idx, pdf_file in enumerate(uploaded_pdfs):
                    try:
                        novos = processar_extrato_bpi(extrair_texto_pdf(pdf_file.read()))
                        if novos:
                            df_novos = _normalizar_movimentos(pd.DataFrame(novos))
                            hashes = set(df_movimentos['Hash_Movimento'].dropna())
                            chaves = set(df_movimentos.apply(_chave_mov, axis=1)) if not df_movimentos.empty else set()
                            filtro = df_novos.apply(lambda r: r['Hash_Movimento'] not in hashes and _chave_mov(r) not in chaves, axis=1)
                            df_f = df_novos[filtro]
                            if not df_f.empty:
                                df_movimentos = _consolidar(pd.concat([df_movimentos, df_f], ignore_index=True))
                                total_novos += len(df_f)
                                logs_proc.append(f"✅ **{pdf_file.name}**: {len(df_f)} novos movimentos importados.")
                            else:
                                logs_proc.append(f"⚠️ **{pdf_file.name}**: todos os movimentos já estavam registados.")
                        else:
                            logs_proc.append(f"❌ **{pdf_file.name}**: não foi possível extrair dados.")
                    except Exception as e:
                        logs_proc.append(f"❌ **{pdf_file.name}**: erro inesperado: {e}")
                    progress_bar.progress((idx + 1) / len(uploaded_pdfs))
                if total_novos:
                    salvar_movimentos(df_movimentos)
                registrar_acao("Importação Extratos", f"Processados {len(uploaded_pdfs)} PDF; {total_novos} movimentos novos.")
                backup_automatico()
                st.success("✨ Processamento concluído!")
                for log in logs_proc:
                    st.markdown(log)

        st.divider()
        st.subheader("Gestão e Reconciliação de Movimentos Bancários")
        filtro_tempo = st.selectbox("Filtrar Período de Visualização de Movimentos:",
                                    ["Últimos 12 Meses", f"Ano Corrente ({ANO})", f"Ano {ANO - 1}",
                                     "Por Reconciliar", "Todo o Histórico Registado"])
        df_display = df_movimentos.copy()
        if not df_display.empty:
            data_maxima = df_display['Data Mov'].max()
            if filtro_tempo == "Últimos 12 Meses" and pd.notnull(data_maxima):
                df_display = df_display[df_display['Data Mov'] >= data_maxima - pd.DateOffset(months=12)]
            elif filtro_tempo.startswith("Ano Corrente"):
                df_display = df_display[df_display['Data Mov'].dt.year == ANO]
            elif filtro_tempo == f"Ano {ANO - 1}":
                df_display = df_display[df_display['Data Mov'].dt.year == ANO - 1]
            elif filtro_tempo == "Por Reconciliar":
                df_display = df_display[df_display['Reconciliado'] != "Sim"]
        df_visual = df_display[[c for c in df_display.columns if 'hash' not in c.lower()]]
        st.markdown(f"**A apresentar {len(df_visual)} movimentos bancários:**")
        st.dataframe(df_visual, width="stretch",
                     column_config={"Data Mov": st.column_config.DateColumn(format="DD/MM/YYYY"),
                                    "Data Val": st.column_config.DateColumn(format="DD/MM/YYYY")})

        st.subheader("✏️ Associar Fracção, Administração, Quotas ou Faturas")
        if not df_movimentos.empty:
            def format_mov_option(x):
                row = df_movimentos.loc[x]
                data_str = row['Data Mov'].strftime('%d/%m/%Y') if pd.notnull(row['Data Mov']) else 's/ data'
                rec = row.get('Reconciliado') == "Sim"
                icon = "✅ [Conciliado]" if rec else "⏳ [Pendente]"
                frac = f"({_txt(row.get('Fracção Associada'), 'Não Identificada')})" if rec else ""
                return f"{icon} {data_str} | {row['Descrição']} | {row['Valor (€)']} € {frac}"

            selected_idx = st.selectbox("Selecione o movimento para reconciliar/editar:",
                                        df_display.index.tolist() or df_movimentos.index.tolist(),
                                        format_func=format_mov_option)
            row_sel = df_movimentos.loc[selected_idx]
            st.info(f"Movimento Selecionado: **{row_sel['Descrição']}** ({row_sel['Valor (€)']} €)")
            with st.form("form_reconciliar"):
                c_frac, c_mes, c_rec = st.columns([2, 3, 1])
                lista_fracoes = ["Não Identificada", ADMIN_FRACAO] + [f for f in contactos_db if f != ADMIN_FRACAO]
                frac_atual = _txt(row_sel.get('Fracção Associada'), 'Não Identificada')
                index_frac = lista_fracoes.index(frac_atual) if frac_atual in lista_fracoes else 0
                nova_fracao = c_frac.selectbox("Atribuir a Fracção / Administração", lista_fracoes, index=index_frac)
                opcoes_meses = [f"{a}-{m:02d}" for a in range(ANO - 2, ANO + 2) for m in range(1, 13)]
                meses_atuais = [m.strip() for m in _txt(row_sel.get('Mes_Ano_Quota')).split(',') if m.strip() in opcoes_meses]
                novos_meses = c_mes.multiselect("Meses de Quota Associados (se aplicável):", opcoes_meses, default=meses_atuais)
                novo_status = c_rec.selectbox("Reconciliado", ["Sim", "Não"], index=0 if row_sel['Reconciliado'] == "Sim" else 1)
                nova_fatura_id = None
                if row_sel['Valor (€)'] < 0:
                    st.markdown("---")
                    st.markdown("🧾 **Vincular Fatura / Despesa Registada:**")
                    opcoes_fat = ["Nenhuma / Não Aplicável"]
                    for _, g in df_gastos.iterrows():
                        opcoes_fat.append(f"{g['ID']} - {_txt(g.get('Fornecedor'), 'N/A')} ({g['Valor (€)']} €)")
                    fat_atual = _txt(row_sel.get('Fatura_Despesa_ID'))
                    default_fat = next((i for i, o in enumerate(opcoes_fat) if fat_atual and o.startswith(f"{fat_atual} - ")), 0)
                    sel_fat = st.selectbox("Selecione a Fatura correspondente a este gasto:", opcoes_fat, index=default_fat)
                    if sel_fat != "Nenhuma / Não Aplicável":
                        nova_fatura_id = sel_fat.split(" - ")[0]
                if st.form_submit_button("Gravar Alterações de Reconciliação"):
                    df_movimentos.loc[selected_idx, 'Fracção Associada'] = nova_fracao
                    df_movimentos.loc[selected_idx, 'Mes_Ano_Quota'] = ", ".join(novos_meses) if novos_meses else None
                    df_movimentos.loc[selected_idx, 'Reconciliado'] = novo_status
                    df_movimentos.loc[selected_idx, 'Administrador Validador'] = obter_info_admin()['nome'] if novo_status == "Sim" else None
                    if row_sel['Valor (€)'] < 0:
                        df_movimentos.loc[selected_idx, 'Fatura_Despesa_ID'] = nova_fatura_id
                        if nova_fatura_id:
                            df_gastos.loc[df_gastos['ID'] == nova_fatura_id, 'Hash_Movimento'] = row_sel.get('Hash_Movimento', '')
                            salvar_gastos(df_gastos)
                    salvar_movimentos(df_movimentos)
                    registrar_acao("Conciliação Bancária",
                                   f"Conciliado movimento de {row_sel['Valor (€)']} € para {nova_fracao} (Fatura: {nova_fatura_id}).")
                    backup_automatico()
                    st.success("Reconciliação atualizada com sucesso!")
                    st.rerun()

    elif menu == "🧾 Gastos":
        st.title("🧾 Gastos e Faturas 🧾")
        st.subheader("🧾 Registo e Anexo de Faturas de Gastos")
        with st.form("form_registo_gasto", clear_on_submit=False):
            cg0, cg1, cg2, cg3 = st.columns([2, 2, 3, 2])
            num_fatura_input = cg0.text_input("N.º da Fatura / Recibo (Ex: FT 2026/123)", placeholder="Obrigatório")
            data_gasto = cg1.date_input("Data da Fatura", datetime.now(), format="DD/MM/YYYY")
            fornecedor = cg2.text_input("Fornecedor / Entidade")
            valor_gasto = cg3.number_input("Valor (€)", min_value=0.0, step=0.01)
            descr_gasto = st.text_input("Descrição da Despesa")
            categoria = st.selectbox("Categoria de Despesa", ["Eletricidade", "Limpeza", "Manutenção", "Seguro", "Comissões Bancárias", "Outros"])
            movs_saida = df_movimentos[df_movimentos['Valor (€)'] < 0] if not df_movimentos.empty else pd.DataFrame()
            opcoes_mov = ["Nenhum / Associar depois"]
            for idx_m, m in movs_saida.iterrows():
                d = m['Data Mov'].strftime('%d/%m/%Y') if pd.notnull(m['Data Mov']) else 's/ data'
                opcoes_mov.append(f"Índice {idx_m} | Data: {d} | {m['Descrição']} ({m['Valor (€)']} €)")
            assoc_mov = st.selectbox("Vincular diretamente a um Movimento Bancário de Saída (Opcional):", opcoes_mov)
            ficheiro_fatura = st.file_uploader("Ficheiro da Fatura (PDF / JPG / PNG)", type=["pdf", "jpg", "jpeg", "png"])
            if st.form_submit_button("Guardar Fatura / Despesa"):
                fatura_id = num_fatura_input.strip()
                if not fatura_id:
                    st.error("❌ Por favor, introduza o número da fatura/recibo.")
                elif fatura_id in set(df_gastos['ID'].dropna().astype(str)):
                    st.error(f"❌ Já existe uma fatura registada com o número '{fatura_id}'.")
                else:
                    nome_ficheiro = ""
                    if ficheiro_fatura is not None:
                        nome_ficheiro = re.sub(r'[\\/:*?"<>| ]', '_', f"{fatura_id}_{ficheiro_fatura.name}")
                        os.makedirs(DIR_ANEXOS, exist_ok=True)
                        caminho = os.path.join(DIR_ANEXOS, nome_ficheiro)
                        with open(caminho, "wb") as f:
                            f.write(ficheiro_fatura.getvalue())
                        publicar(caminho, f"Anexo da fatura {fatura_id}")
                    hash_vinc = ""
                    if assoc_mov != "Nenhum / Associar depois":
                        mov_idx = int(assoc_mov.split(" | ")[0].replace("Índice ", "").strip())
                        hash_vinc = df_movimentos.loc[mov_idx, 'Hash_Movimento']
                        df_movimentos.loc[mov_idx, 'Fatura_Despesa_ID'] = fatura_id
                        df_movimentos.loc[mov_idx, 'Fracção Associada'] = ADMIN_FRACAO
                        df_movimentos.loc[mov_idx, 'Reconciliado'] = "Sim"
                        df_movimentos.loc[mov_idx, 'Administrador Validador'] = obter_info_admin()['nome']
                        salvar_movimentos(df_movimentos)
                    nova = {"ID": fatura_id, "Data": data_gasto.strftime("%Y-%m-%d"), "Fornecedor": fornecedor,
                            "Descrição": descr_gasto, "Valor (€)": valor_gasto, "Categoria": categoria,
                            "Nome_Ficheiro": nome_ficheiro, "Hash_Movimento": hash_vinc}
                    df_gastos = pd.concat([df_gastos, pd.DataFrame([nova])], ignore_index=True)
                    salvar_gastos(df_gastos)
                    registrar_acao("Registo de Gasto", f"Adicionada fatura '{fatura_id}' de {valor_gasto} €.")
                    backup_automatico()
                    st.success(f"Fatura '{fatura_id}' registada com sucesso!")
                    st.rerun()
        st.divider()
        st.subheader("Faturas Registadas no Sistema")
        st.dataframe(df_gastos, width="stretch", hide_index=True)
        com_anexo = df_gastos[df_gastos['Nome_Ficheiro'].notna() & (df_gastos['Nome_Ficheiro'].astype(str).str.strip() != "")]
        if not com_anexo.empty:
            fat_sel = st.selectbox("Ver anexo da fatura:", com_anexo['ID'].astype(str).tolist())
            nome = com_anexo.loc[com_anexo['ID'].astype(str) == fat_sel, 'Nome_Ficheiro'].iloc[0]
            botao_download_anexo(DIR_ANEXOS, str(nome), key=f"dl_fat_{fat_sel}")

    elif menu == "📝 Actas":
        st.title("📝 Actas de Assembleia 📝")
        with st.form("form_acta"):
            ca1, ca2 = st.columns(2)
            num_acta = ca1.text_input("Número / Título da Acta")
            data_acta = ca2.date_input("Data da Reunião", datetime.now(), format="DD/MM/YYYY")
            conteudo = st.text_area("Transcrição Completa ou Resumo da Acta", height=150)
            anexo_acta = st.file_uploader("Anexo em PDF/Imagem da Acta Assinada", type=["pdf", "jpg", "jpeg", "png"])
            if st.form_submit_button("Registar Acta"):
                if not num_acta.strip():
                    st.error("❌ Indique o número/título da acta.")
                else:
                    nome_anexo = ""
                    if anexo_acta is not None:
                        nome_anexo = re.sub(r'[\\/:*?"<>| ]', '_', f"Acta_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{anexo_acta.name}")
                        os.makedirs(DIR_ACTAS, exist_ok=True)
                        caminho = os.path.join(DIR_ACTAS, nome_anexo)
                        with open(caminho, "wb") as f:
                            f.write(anexo_acta.getvalue())
                        publicar(caminho, f"Anexo da acta {num_acta}")
                    novo_id = max([int(a.get("id", 0)) for a in actas_db] + [0]) + 1
                    actas_db.append({"id": novo_id, "titulo": num_acta.strip(), "data": data_acta.strftime("%Y-%m-%d"),
                                     "texto": conteudo, "anexo": nome_anexo})
                    salvar_actas(actas_db)
                    registrar_acao("Registo de Acta", f"Adicionada acta: {num_acta}.")
                    backup_automatico()
                    st.success("Acta guardada com sucesso!")
                    st.rerun()
        st.divider()
        st.subheader("Actas Registadas")
        for acta in actas_db:
            with st.expander(f"📌 {acta['titulo']} - Data: {acta['data']}"):
                st.write(acta['texto'])
                botao_download_anexo(DIR_ACTAS, acta.get('anexo'), key=f"dl_acta_adm_{acta.get('id')}")

    elif menu == "📇 Condóminos":
        st.title("📇 Gestão de Condóminos 📇")
        st.info("💡 **Dica:** Pode editar diretamente na tabela abaixo.")
        rows = [{"Fracção": f, "Nome do Titular": i.get('nome', ''), "Telemóvel": i.get('telemovel', ''),
                 "E-mail": i.get('email', ''), "NIF": i.get('nif', ''), "Quota Mensal (€)": i.get('quota', 15.0),
                 "Perfil": i.get('perfil', 'Morador')}
                for f, i in contactos_db.items() if f != ADMIN_FRACAO]
        df_editado = st.data_editor(
            pd.DataFrame(rows), width="stretch", hide_index=True,
            column_config={
                "Fracção": st.column_config.TextColumn("Fracção", required=True),
                "Nome do Titular": st.column_config.TextColumn("Nome do Titular", required=True),
                "Telemóvel": st.column_config.TextColumn("Telemóvel"),
                "E-mail": st.column_config.TextColumn("E-mail", required=True),
                "NIF": st.column_config.TextColumn("NIF"),
                "Quota Mensal (€)": st.column_config.NumberColumn("Quota Mensal (€)", min_value=0.0, format="%.2f"),
                "Perfil": st.column_config.SelectboxColumn("Perfil", options=["Morador", "Ambos", "Administrador"], required=True)
            })
        if st.button("💾 Guardar Alterações na Tabela de Condóminos"):
            fr = [str(x).strip() for x in df_editado["Fracção"].tolist()]
            if len(fr) != len(set(fr)):
                st.error("❌ Erro: existem fracções duplicadas.")
            else:
                novo = {ADMIN_FRACAO: contactos_db.get(ADMIN_FRACAO, {})} if ADMIN_FRACAO in contactos_db else {}
                for _, row in df_editado.iterrows():
                    k = str(row["Fracção"]).strip()
                    antigo = contactos_db.get(k, {})
                    quota = row["Quota Mensal (€)"]
                    novo[k] = {"nome": _txt(row["Nome do Titular"]), "email": _txt(row["E-mail"]).strip(),
                               "telemovel": _txt(row["Telemóvel"]), "nif": _txt(row["NIF"]),
                               "quota": float(quota) if pd.notnull(quota) else 0.0,
                               "perfil": _txt(row["Perfil"], "Morador"),
                               "password": antigo.get('password', hash_pwd(PWD_DEFAULT)),
                               "must_change": antigo.get('must_change', True)}
                contactos_db = novo
                salvar_contactos(contactos_db)
                registrar_acao("Edição de Condóminos", "Actualização da tabela de condóminos.")
                backup_automatico()
                st.success("✅ Condóminos atualizados com sucesso!")
                st.rerun()
        st.divider()
        st.subheader("🔑 Redefinir Palavra-passe de um Condómino")
        with st.form("form_reset_pwd"):
            fracao_target = st.selectbox("Selecione a Fracção:", list(contactos_db.keys()))
            nova_temp = st.text_input("Nova Palavra-passe Temporária", value=PWD_DEFAULT)
            if st.form_submit_button("Redefinir Palavra-passe e Forçar Alteração"):
                contactos_db[fracao_target]['password'] = hash_pwd(nova_temp)
                contactos_db[fracao_target]['must_change'] = True
                salvar_contactos(contactos_db)
                registrar_acao("Reset de Password", f"Palavra-passe redefinida para {fracao_target}.")
                backup_automatico()
                st.success(f"Palavra-passe de {fracao_target} redefinida com sucesso.")

    elif menu == "🛡️ Auditoria":
        st.title("🛡️ Auditoria & Backups 🛡️")
        st.markdown("### 📥 Criar e Transferir Cópia de Segurança")
        st.download_button(
            label="⬇️ Transferir Backup Completo (.zip)", data=gerar_backup_zip().read(),
            file_name=f"Backup_Condominio_Fontana2_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip",
            mime="application/zip", width="stretch")
        st.divider()
        st.markdown("### 🔄 Restaurar Backup (Fusão Inteligente)")
        st.warning("⚠️ Ao enviar um backup `.zip`, o sistema faz uma **fusão (merge)** com os dados actuais.")
        backup_submetido = st.file_uploader("Selecione o ficheiro `.zip` do backup", type=["zip"])
        if backup_submetido is not None and st.button("🚀 Processar e Fundir Dados do Backup"):
            with st.spinner("A restaurar dados..."):
                sucesso, relatorio = restaurar_backup_zip(backup_submetido)
            if sucesso:
                st.success("✅ Restauro e fusão concluídos!")
                for linha in relatorio:
                    st.write(f"- {linha}")
                registrar_acao("Restauro de Backup", "Fusão de ficheiro ZIP de backup.")
                backup_automatico()
            else:
                for erro in relatorio:
                    st.error(erro)
        st.divider()
        st.subheader("📋 Diário de Auditoria")
        logs = carregar_logs()
        st.write(f"Total de entradas no diário de auditoria: **{len(logs)}**")
        if logs:
            df_logs = pd.DataFrame(logs)
            st.dataframe(df_logs.sort_values(by="timestamp", ascending=False), width="stretch", hide_index=True)
            st.download_button("📥 Transferir Historial de Auditoria (CSV)", data=df_logs.to_csv(index=False).encode('utf-8'),
                               file_name=f"auditoria_{datetime.now().strftime('%Y%m%d')}.csv", mime="text/csv")
        else:
            st.info("Ainda não foram registadas actividades no sistema.")

# =====================================================================
# VISTA MORADOR / CONDÓMINO
# =====================================================================
else:
    fracao_user = st.session_state['user_fracao']
    st.title(f"🏠 Portal do Condómino - Fracção {fracao_user}")
    if not df_movimentos.empty:
        movs_fracao = df_movimentos[(df_movimentos['Fracção Associada'] == fracao_user) &
                                    (df_movimentos['Valor (€)'] > 0) &
                                    (df_movimentos['Reconciliado'] == "Sim")]
    else:
        movs_fracao = pd.DataFrame(columns=EXPECTED_MOV_COLS)

    if menu == "📊 O Meu Plano":
        st.subheader("Estado de Pagamento das Quotas Mensais (Últimos 24 Meses)")
        st.info("💡 **Dica:** Clique num mês pago para abrir o recibo correspondente.")
        hoje = datetime.now()
        meses_24 = []
        for i in range(24):
            m, a = hoje.month - i, hoje.year
            while m <= 0:
                m += 12
                a -= 1
            meses_24.append(f"{a}-{m:02d}")
        meses_24.reverse()
        meses_pagos = set()
        for q in movs_fracao['Mes_Ano_Quota'].dropna():
            meses_pagos.update(x.strip() for x in str(q).split(',') if x.strip())
        st.markdown("""<style>
            div[data-testid="stColumn"] div[data-testid="stButton"] button {
                width: 100% !important; height: 70px !important;
                white-space: pre-wrap !important; border-radius: 8px !important; }
            </style>""", unsafe_allow_html=True)
        cols = st.columns(8)
        for idx, m_str in enumerate(meses_24):
            col = cols[idx % 8]
            if m_str in meses_pagos:
                if col.button(f"✅ {m_str}\n\nPago", key=f"btnPago_{m_str}", type="primary"):
                    st.session_state['jump_to_mes'] = m_str
                    st.session_state['current_tab'] = "🧾 Recibos"
                    st.rerun()
            else:
                col.button(f"❌ {m_str}\n\nPendente", key=f"btnPend_{m_str}", disabled=True)

    elif menu == "🧾 Recibos":
        st.subheader("🧾 Emitir e Transferir Recibo de Quotas")
        if not movs_fracao.empty:
            options = movs_fracao.index.tolist()
            default_idx = 0
            mes_pre = st.session_state.pop('jump_to_mes', None)
            if mes_pre:
                for i_opt, idx_opt in enumerate(options):
                    if mes_pre in [x.strip() for x in _txt(df_movimentos.loc[idx_opt, 'Mes_Ano_Quota']).split(',')]:
                        default_idx = i_opt
                        break

            def fmt(x):
                d = df_movimentos.loc[x, 'Data Mov']
                return (f"Data: {d.strftime('%d/%m/%Y') if pd.notnull(d) else 'N/A'} | "
                        f"Valor: {df_movimentos.loc[x, 'Valor (€)']} € | Quota(s): {_txt(df_movimentos.loc[x, 'Mes_Ano_Quota'], '-')}")

            mov_sel_idx = st.selectbox("Selecione a Transação de Pagamento:", options, index=default_idx, format_func=fmt)
            mov_sel = df_movimentos.loc[mov_sel_idx]
            info_prop = contactos_db.get(fracao_user, {})
            d_ref = mov_sel['Data Val'] if pd.notnull(mov_sel['Data Val']) else mov_sel['Data Mov']
            data_transferencia = d_ref.strftime('%d/%m/%Y') if pd.notnull(d_ref) else 'N/A'
            meses_pagos = _txt(mov_sel.get('Mes_Ano_Quota'), 'Quota Regular')
            admin_validador = _txt(mov_sel.get('Administrador Validador'))
            if admin_validador.strip() in ['', 'Administrador do Condomínio']:
                admin_validador = obter_info_admin()['nome']
            cargo_admin = 'Administrador do Condomínio'
            hash_val = _txt(mov_sel.get('Hash_Movimento'))
            ref_id = hash_val[:8].upper() if len(hash_val) >= 8 else f"REC-{mov_sel.name}"
            dados_recibo = {
                'ref_id': ref_id, 'data_emissao': datetime.now().strftime('%d/%m/%Y'), 'fracao': fracao_user,
                'titular': info_prop.get('nome', 'Condómino'), 'nif': info_prop.get('nif') or 'N/A',
                'valor': float(mov_sel['Valor (€)']), 'meses_pagos': meses_pagos,
                'data_processamento': data_transferencia, 'conta_bancaria': '9-3085758-000-001'
            }
            # Firma do administrador que validou o movimento
            email_validador = next((i.get('email') for i in contactos_db.values() if i.get('nome') == admin_validador), None)
            firma_path = os.path.join(DIR_FIRMAS, f"{email_validador}_firma.png") if email_validador else None
            if firma_path and not garantir_local(firma_path):
                firma_path = None
            pdf_bytes = gerar_recibo_pdf(dados_recibo, {'nome': admin_validador, 'cargo': cargo_admin}, firma_path)
            with st.expander("👁️ Pré-visualização do Recibo"):
                st.code(f"""RECIBO DE PAGAMENTO DE CONDOMÍNIO
PRACETA JOSÉ FONTANA N.º 2 - PÓVOA DE SANTA IRIA
N.º Recibo / Ref: {ref_id}
Data de Emissão: {dados_recibo['data_emissao']}
Fracção: {fracao_user}
Titular: {dados_recibo['titular']}
NIF: {dados_recibo['nif']}
Valor Recebido: {dados_recibo['valor']:.2f} €
Referente a: {meses_pagos}
Data da Transferência: {data_transferencia}
Conta Bancária: {dados_recibo['conta_bancaria']}
Validado por: {admin_validador} ({cargo_admin})""", language="text")
            st.download_button("📥 Transferir Recibo (PDF)", data=pdf_bytes,
                               file_name=f"Recibo_Condominio_{fracao_user}_{ref_id}.pdf",
                               mime="application/pdf", width="stretch")
        else:
            st.info("Não existem pagamentos validados para esta fracção até ao momento.")

    elif menu == "📝 Actas":
        st.subheader("📝 Consulta de Actas das Assembleias")
        if actas_db:
            for acta in actas_db:
                with st.expander(f"📌 {acta['titulo']} - {acta['data']}"):
                    st.write(acta['texto'])
                    botao_download_anexo(DIR_ACTAS, acta.get('anexo'), key=f"dl_acta_{acta.get('id')}")
        else:
            st.info("Ainda não existem actas disponibilizadas.")

# --- RODAPÉ / SESSÃO ---
st.sidebar.divider()
if st.session_state.get('user_fracao') in contactos_db:
    with st.sidebar.expander("🔑 Alterar a minha palavra-passe"):
        with st.form("form_minha_pwd", clear_on_submit=True):
            atual = st.text_input("Palavra-passe actual", type="password")
            nova = st.text_input("Nova palavra-passe", type="password")
            conf = st.text_input("Confirmar", type="password")
            if st.form_submit_button("Alterar"):
                fr = st.session_state['user_fracao']
                if not verificar_pwd(atual, contactos_db[fr].get('password')):
                    st.error("Palavra-passe actual incorrecta.")
                elif nova != conf or len(nova) < 8:
                    st.error("Não coincidem ou têm menos de 8 caracteres.")
                else:
                    contactos_db[fr]['password'] = hash_pwd(nova)
                    contactos_db[fr]['must_change'] = False
                    salvar_contactos(contactos_db)
                    registrar_acao("Alteração de Password", f"Utilizador {fr} alterou a palavra-passe.")
                    st.success("Palavra-passe alterada.")
if st.sidebar.button("Terminar Sessão 🚪"):
    registrar_acao("Logout", f"O utilizador {st.session_state.get('user_email')} terminou a sessão.")
    for k in list(st.session_state.keys()):
        del st.session_state[k]
    st.rerun()
