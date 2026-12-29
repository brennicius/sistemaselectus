# Hora de Salvador (UTC-3): o servidor online roda em UTC e gravava tudo 3 horas adiantado (29/12/2026)
import os as _os, time as _time
if hasattr(_time, 'tzset'):      # só existe no Linux; no Windows vale a hora do computador
    _os.environ['TZ'] = '<-03>3'
    _time.tzset()

from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file
import sqlite3, os, math, io, json
import pandas as pd
from datetime import datetime, date, timedelta
import movimentos

app = Flask(__name__)
app.secret_key = 'selectus_cozinha_2024'
app.config['TEMPLATES_AUTO_RELOAD'] = True

FLUXO_SENHA = 'Panda2023!'

# Banco: no Railway, DB_PATH aponta para o Volume persistente (/data/cozinha.db),
# que sobrevive aos deploys. Localmente, sem DB_PATH, usa o cozinha.db da pasta.
_DB_REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cozinha.db')
DB = os.environ.get('DB_PATH') or _DB_REPO
DB_PERSISTENTE = bool(os.environ.get('DB_PATH'))
BACKUP_DIR = os.path.join(os.path.dirname(DB), 'backups')

if DB != _DB_REPO and not os.path.exists(DB):
    # Primeira subida com Volume vazio: semeia com o banco do repositório
    import shutil as _shutil
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    if os.path.exists(_DB_REPO):
        _shutil.copy2(_DB_REPO, DB)
        print(f'[DB] Volume vazio: copiado {_DB_REPO} -> {DB}', flush=True)
print(f'[DB] usando {DB} (persistente={DB_PERSISTENTE})', flush=True)


def _backup_db(motivo='manual', manter=30):
    """Copia o banco atual para BACKUP_DIR e mantém só os N mais recentes."""
    import shutil as _sh
    if not os.path.exists(DB):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    nome = f"cozinha_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}_{motivo}.db"
    destino = os.path.join(BACKUP_DIR, nome)
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(destino)
    src.backup(dst)  # cópia consistente mesmo com o app em uso
    dst.close(); src.close()
    arqs = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith('.db'))
    for velho in arqs[:-manter]:
        try:
            os.remove(os.path.join(BACKUP_DIR, velho))
        except Exception:
            pass
    return destino

CATS1_INSUMO = ['Fornecedor', 'Mercado', 'Administrativo']

CATEGORIAS = [
    ('Cuscuz',         'bg-warning text-dark'),
    ('Saladas gourmet','bg-success'),
    ('Frutas',         'bg-danger'),
    ('Sanduíches',     'bg-primary'),
    ('Sobremesas',     'bg-purple'),
    ('Sobremesas especiais', 'bg-purple'),
    ('Base saladas',   'bg-secondary'),
    ('Produção',       'bg-dark text-white'),
    ('Poke',           'bg-info text-dark'),
    ('Saladas +P',     'bg-teal'),
    ('Pratos',         'bg-orange'),
    ('Pratos Premium', 'bg-danger'),
]

def _to_br(value, decimals):
    """Converte float para formato brasileiro: 1234.56 → 1.234,56"""
    if value is None:
        return '—'
    s = f'{float(value):,.{decimals}f}'
    return s.replace(',', 'X').replace('.', ',').replace('X', '.')

@app.template_filter('brl')
def brl_filter(value, decimals=2):
    """Formata como moeda brasileira: R$ 1.234,56"""
    return 'R$ ' + _to_br(value, decimals)

@app.template_filter('num_br')
def num_br_filter(value, decimals=2):
    """Formata número no padrão brasileiro"""
    return _to_br(value, decimals)

@app.template_filter('data_br')
def data_br_filter(value):
    """Converte YYYY-MM-DD para DD/MM/YYYY"""
    if not value:
        return '—'
    try:
        p = str(value).split('-')
        return f'{p[2]}/{p[1]}/{p[0]}'
    except Exception:
        return value

# Known conversions between purchase unit and usage unit
CONV = {
    ('kg','g'): 1000, ('kg','mg'): 1000000, ('kg','kg'): 1,
    ('g','g'): 1,     ('g','mg'): 1000,
    ('L','ml'): 1000, ('L','cl'): 100, ('L','L'): 1,
    ('ml','ml'): 1,
    ('un','un'): 1,
}

def conv_factor(from_u, to_u):
    if not from_u or not to_u:
        return None
    if from_u == to_u:
        return 1
    return CONV.get((from_u.strip(), to_u.strip()))

def get_db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    movimentos.ligar_origem(c)
    return c

def init_db():
    db = get_db()
    db.executescript('''
        CREATE TABLE IF NOT EXISTS insumos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            unidade_compra TEXT NOT NULL,
            preco_compra REAL,
            unidade_uso TEXT NOT NULL,
            fator_conversao REAL NOT NULL DEFAULT 1,
            qtd_por_embalagem REAL,
            unid_embalagem TEXT
        );
        CREATE TABLE IF NOT EXISTS produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            descricao TEXT,
            rendimento REAL DEFAULT 1,
            unidade_rendimento TEXT DEFAULT 'un'
        );
        CREATE TABLE IF NOT EXISTS ficha_tecnica (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto_id INTEGER NOT NULL,
            insumo_id INTEGER NOT NULL,
            quantidade REAL NOT NULL,
            FOREIGN KEY (produto_id) REFERENCES produtos(id) ON DELETE CASCADE,
            FOREIGN KEY (insumo_id) REFERENCES insumos(id)
        );
    ''')

    # Migrations
    for col in ['qtd_por_embalagem REAL', 'unid_embalagem TEXT',
                'produto_vinculado_id INTEGER']:
        try:
            db.execute(f'ALTER TABLE insumos ADD COLUMN {col}')
        except Exception:
            pass
    for col in ['categoria TEXT', 'valor_referencia REAL',
                "status_revisao TEXT DEFAULT 'nao_revisada'",
                "status_revisao_custo TEXT DEFAULT 'nao_revisado'",
                'data_revisao TEXT',
                'data_revisao_custo TEXT']:
        try:
            db.execute(f'ALTER TABLE produtos ADD COLUMN {col}')
        except Exception:
            pass
    for col in ["status_revisao_custo TEXT DEFAULT 'nao_revisado'",
                'data_revisao_custo TEXT',
                "status_revisao_nome TEXT DEFAULT 'nao_revisado'",
                'observacao TEXT',
                'categoria TEXT',
                'aproveitamento REAL DEFAULT 100',
                'fornecedor TEXT',
                "status_revisao_fp TEXT DEFAULT 'nao_revisado'",
                'estoque_atual REAL DEFAULT 0',
                'estoque_minimo REAL DEFAULT 0',
                'qtd_minima_compra REAL',
                'unid_minima_compra TEXT']:
        try:
            db.execute(f'ALTER TABLE insumos ADD COLUMN {col}')
        except Exception:
            pass
    for col in ['observacao TEXT']:
        try:
            db.execute(f'ALTER TABLE produtos ADD COLUMN {col}')
        except Exception:
            pass
    db.executescript('''
        CREATE TABLE IF NOT EXISTS historico_precos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            insumo_id INTEGER NOT NULL,
            preco_anterior REAL,
            preco_novo REAL,
            data_registro TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS historico_custo_fichas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto_id INTEGER NOT NULL,
            custo_anterior REAL,
            custo_novo REAL NOT NULL,
            data_registro TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS estoque_revenda (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            categoria TEXT NOT NULL,
            subcategoria TEXT,
            nome TEXT NOT NULL,
            unidade TEXT DEFAULT 'un',
            estoque_atual REAL DEFAULT 0,
            estoque_minimo REAL DEFAULT 0,
            ativo INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS historico_precos_revenda (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto_id INTEGER NOT NULL,
            preco_anterior REAL,
            preco_novo REAL,
            fornecedor TEXT,
            data_registro TEXT DEFAULT CURRENT_TIMESTAMP
        );
    ''')
    for _col in ('preco REAL', 'fornecedor TEXT'):
        try:
            db.execute(f'ALTER TABLE estoque_revenda ADD COLUMN {_col}')
        except Exception:
            pass
    # Seed inicial: registra custo atual de cada ficha se tabela vazia
    if db.execute('SELECT COUNT(*) FROM historico_custo_fichas').fetchone()[0] == 0:
        from datetime import datetime as _dt
        _now = _dt.now().strftime('%Y-%m-%d %H:%M:%S')
        for p_row in db.execute('SELECT id FROM produtos').fetchall():
            pid = p_row[0]
            rows = db.execute('''SELECT ft.quantidade, i.preco_compra, i.fator_conversao, i.produto_vinculado_id
                FROM ficha_tecnica ft JOIN insumos i ON i.id=ft.insumo_id WHERE ft.produto_id=?''', (pid,)).fetchall()
            total = 0.0; ok = True
            for r in rows:
                if r[3]: ok = False; break
                if r[1] is not None: total += r[0] * r[1] / r[2]
                else: ok = False; break
            if ok and total > 0:
                db.execute('INSERT INTO historico_custo_fichas (produto_id, custo_anterior, custo_novo, data_registro) VALUES (?,?,?,?)',
                           (pid, None, round(total, 6), _now))
    db.commit()

    db.executescript('''
        CREATE TABLE IF NOT EXISTS requisicoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'aberto',
            observacao TEXT,
            criado_em TEXT DEFAULT CURRENT_TIMESTAMP,
            fechado_em TEXT
        );
        CREATE TABLE IF NOT EXISTS requisicao_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requisicao_id INTEGER NOT NULL,
            insumo_id INTEGER NOT NULL,
            qtd_enviada REAL NOT NULL,
            qtd_retornada REAL,
            FOREIGN KEY (requisicao_id) REFERENCES requisicoes(id) ON DELETE CASCADE,
            FOREIGN KEY (insumo_id) REFERENCES insumos(id)
        );
    ''')
    db.commit()

    # Criar produto inicial apenas se ainda não existir nenhum produto
    if not db.execute('SELECT 1 FROM produtos').fetchone():

        db.execute("INSERT INTO produtos (nome,descricao,rendimento,unidade_rendimento) VALUES(?,?,?,?)",
                   ('Salada Teriaky +P', '240 g', 1, 'un'))
        pid = db.execute('SELECT last_insert_rowid()').fetchone()[0]

        for nome, qty in [
            ('Frango Marinado', 80), ('Base Salada +P', 1), ('Mussarela Búfala', 20),
            ('Parmesão', 10), ('Tomate Seco', 10), ('Gergelim', 3), ('Molho Tarê', 30),
            ('Embalagem Bowl para Salada', 1), ('Kit Talher', 1),
            ('Etiqueta de Validade', 1), ('Etiqueta 90x40 Sanduíches/Saladas/Cuscuz', 1),
        ]:
            row = db.execute('SELECT id FROM insumos WHERE nome=?', (nome,)).fetchone()
            if row:
                db.execute('INSERT INTO ficha_tecnica (produto_id,insumo_id,quantidade) VALUES(?,?,?)', (pid, row['id'], qty))

    # Registro de Produção
    db.executescript('''
        CREATE TABLE IF NOT EXISTS registros_producao (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT NOT NULL,
            rodada TEXT NOT NULL,
            status TEXT DEFAULT 'planejado',
            observacoes TEXT,
            criado_em TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS registro_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            registro_id INTEGER NOT NULL REFERENCES registros_producao(id) ON DELETE CASCADE,
            ordem INTEGER DEFAULT 0,
            categoria TEXT,
            produto TEXT NOT NULL,
            qtd_planejada INTEGER,
            qtd_portugues INTEGER,
            qtd_amaro INTEGER,
            qtd_izabel INTEGER,
            qtd_agnus INTEGER,
            qtd_produzida INTEGER,
            concluido INTEGER DEFAULT 0,
            observacao TEXT
        );
    ''')
    db.commit()

    # Troca de placa de contagem do café: a leitura bruta recomeça do zero na data da troca.
    # cafe_leituras guarda a leitura exata do equipamento; cafe_leituras_calc soma a contagem
    # final da placa antiga (offset) às leituras a partir da troca, para os deltas continuarem certos.
    _cols_cafe = ['expresso','curto','duplo','americano','capuccino','cafe_leite','cafe_leite_curto',
                  'achoc_kitkat','capp_alpino','achoc_alpino','mocaccino_2f','achoc_2f']
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='cafe_leituras'").fetchone():
        db.execute('CREATE TABLE IF NOT EXISTS cafe_trocas_placa ('
                   'id INTEGER PRIMARY KEY AUTOINCREMENT, maquina_id INTEGER NOT NULL, '
                   'data TEXT NOT NULL, observacao TEXT, '
                   + ', '.join(f'{c} INTEGER DEFAULT 0' for c in _cols_cafe) + ')')
        _ajustadas = ', '.join(
            f'l.{c} + COALESCE((SELECT SUM(t.{c}) FROM cafe_trocas_placa t '
            f'WHERE t.maquina_id = l.maquina_id AND t.data <= l.data), 0) AS {c}'
            for c in _cols_cafe)
        _brutas = ', '.join(c[1] for c in db.execute('PRAGMA table_info(cafe_leituras)')
                            if c[1] not in _cols_cafe and c[1] not in ('id', 'maquina_id', 'data'))
        db.execute('DROP VIEW IF EXISTS cafe_leituras_calc')
        db.execute(f'CREATE VIEW cafe_leituras_calc AS SELECT l.id, l.maquina_id, l.data, {_ajustadas}'
                   + (f', {", ".join("l." + b for b in _brutas.split(", "))}' if _brutas else '')
                   + ' FROM cafe_leituras l')
        db.commit()

    # Insumo vinculado a uma sub-receita usa a mesma unidade do rendimento da ficha
    db.execute('''UPDATE insumos SET
                      unidade_uso    = (SELECT p.unidade_rendimento FROM produtos p WHERE p.id = insumos.produto_vinculado_id),
                      unidade_compra = (SELECT p.unidade_rendimento FROM produtos p WHERE p.id = insumos.produto_vinculado_id)
                  WHERE produto_vinculado_id IS NOT NULL
                    AND EXISTS (SELECT 1 FROM produtos p WHERE p.id = insumos.produto_vinculado_id
                                AND p.unidade_rendimento IS NOT NULL
                                AND p.unidade_rendimento != COALESCE(insumos.unidade_uso, ''))''')
    db.commit()

    # Migrations para estoque central e rastreamento de consumo
    try:
        db.execute('ALTER TABLE insumos ADD COLUMN estoque_central REAL DEFAULT 0')
    except Exception:
        pass
    try:
        db.execute('ALTER TABLE requisicoes ADD COLUMN nf_origem_id INTEGER')
    except Exception:
        pass
    # Migrations para os destinos Agnus Kits, Amaro 2 e Bahia no registro de produção
    try:
        db.execute('ALTER TABLE insumos ADD COLUMN cat1 TEXT')
    except Exception:
        pass
    # Local padrao do insumo no estoque: Cozinha, Central ou Ambos (sugestao inicial pelo saldo atual)
    try:
        db.execute('ALTER TABLE insumos ADD COLUMN local_estoque TEXT')
    except Exception:
        pass
    # Data em que o Local do insumo foi revisado por alguem (vazio = ainda nao revisado)
    try:
        db.execute('ALTER TABLE insumos ADD COLUMN local_revisado_em TEXT')
    except Exception:
        pass
    db.execute("UPDATE insumos SET local_estoque = CASE WHEN COALESCE(estoque_central,0) > 0 AND COALESCE(estoque_atual,0) > 0 THEN 'Ambos' WHEN COALESCE(estoque_central,0) > 0 THEN 'Central' ELSE 'Cozinha' END WHERE local_estoque IS NULL OR local_estoque = ''")
    db.commit()
    # Repositorio de documentos da empresa: guarda so o link (os arquivos ficam no Google Drive)
    db.execute('CREATE TABLE IF NOT EXISTS documentos (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, categoria TEXT NOT NULL, link TEXT NOT NULL, validade TEXT, observacao TEXT, criado_em TEXT)')
    db.commit()
    # Precos de outros fornecedores. O principal continua em insumos.fornecedor / preco_compra
    db.execute('CREATE TABLE IF NOT EXISTS insumo_fornecedores (id INTEGER PRIMARY KEY AUTOINCREMENT, insumo_id INTEGER NOT NULL REFERENCES insumos(id) ON DELETE CASCADE, fornecedor TEXT NOT NULL COLLATE NOCASE, preco REAL NOT NULL, data_compra TEXT, UNIQUE(insumo_id, fornecedor))')
    db.commit()
    try:
        db.execute("ALTER TABLE registros_producao ADD COLUMN tipo TEXT DEFAULT 'pereciveis'")
    except Exception:
        pass
    for col in ('qtd_agnus_kits', 'qtd_amaro2', 'qtd_bahia', 'qtd_central', 'env_agnus_kits', 'env_amaro2', 'env_bahia', 'env_central'):
        try:
            db.execute(f'ALTER TABLE registro_itens ADD COLUMN {col} INTEGER')
        except Exception:
            pass
    db.executescript('''
        CREATE TABLE IF NOT EXISTS requisicao_consumos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requisicao_id INTEGER NOT NULL,
            item_id INTEGER NOT NULL,
            insumo_id INTEGER NOT NULL,
            data TEXT NOT NULL,
            qtd_consumida REAL NOT NULL DEFAULT 0,
            qtd_sobra REAL,
            obs TEXT,
            criado_em TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS insumo_ajuste_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            insumo_id INTEGER NOT NULL,
            data TEXT NOT NULL,
            estoque_cozinha_antes REAL,
            estoque_central_antes REAL,
            estoque_cozinha_depois REAL,
            estoque_central_depois REAL,
            obs TEXT
        );
        CREATE TABLE IF NOT EXISTS nf_entradas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            numero TEXT,
            serie TEXT,
            fornecedor TEXT,
            cnpj TEXT,
            data_emissao TEXT,
            total REAL,
            status TEXT DEFAULT 'pendente',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS nf_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nf_id INTEGER NOT NULL,
            descricao_nf TEXT,
            qtd_nf REAL,
            unid_nf TEXT,
            vlr_unit REAL,
            total_item REAL,
            insumo_id INTEGER,
            qtd_entrada REAL,
            confirmado INTEGER DEFAULT 0,
            obs TEXT,
            FOREIGN KEY (nf_id) REFERENCES nf_entradas(id) ON DELETE CASCADE,
            FOREIGN KEY (insumo_id) REFERENCES insumos(id)
        );
        CREATE TABLE IF NOT EXISTS ep_fornecedores (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL UNIQUE,
            ativo INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS pedidos (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            fornecedor_id       INTEGER NOT NULL,
            valor_previsto      REAL,
            data_prevista       TEXT,
            status              TEXT NOT NULL DEFAULT 'aberto',
            recebido_por        TEXT,
            recebido_em         TEXT,
            obs                 TEXT,
            criado_em           TEXT DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (fornecedor_id) REFERENCES ep_fornecedores(id)
        );
        CREATE TABLE IF NOT EXISTS ep_lancamentos (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            fornecedor_id       INTEGER NOT NULL,
            data_entrada        TEXT NOT NULL,
            numero_nf           TEXT,
            valor               REAL NOT NULL,
            tipo_pagamento      TEXT NOT NULL DEFAULT 'prazo',
            data_vencimento     TEXT,
            pago                INTEGER NOT NULL DEFAULT 0,
            confirmado_fin      INTEGER NOT NULL DEFAULT 0,
            confirmado_fin_em   TEXT,
            obs                 TEXT,
            criado_em           TEXT DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (fornecedor_id) REFERENCES ep_fornecedores(id)
        );
    ''')
    db.commit()
    # migration: adiciona pedido_id se ainda não existir
    try:
        db.execute('ALTER TABLE ep_lancamentos ADD COLUMN pedido_id INTEGER REFERENCES pedidos(id)')
        db.commit()
    except Exception:
        pass
    # migration: ep_fornecedor_id em insumos
    try:
        db.execute('ALTER TABLE insumos ADD COLUMN ep_fornecedor_id INTEGER REFERENCES ep_fornecedores(id)')
        db.commit()
    except Exception:
        pass
    # migration: data_prevista_pgto em ep_lancamentos
    try:
        db.execute('ALTER TABLE ep_lancamentos ADD COLUMN data_prevista_pgto TEXT')
        db.commit()
    except Exception:
        pass
    # tabelas do fluxo de caixa
    db.executescript('''
        CREATE TABLE IF NOT EXISTS fluxo_clientes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            nome      TEXT NOT NULL,
            ativo     INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS fluxo_entradas (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            data       TEXT NOT NULL,
            descricao  TEXT,
            valor      REAL NOT NULL,
            cliente_id INTEGER REFERENCES fluxo_clientes(id),
            criado_em  TEXT DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS fluxo_categorias (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo  TEXT NOT NULL CHECK(tipo IN ('custo','despesa')),
            nome  TEXT NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS fluxo_saidas (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            data         TEXT NOT NULL,
            descricao    TEXT,
            valor        REAL NOT NULL,
            categoria_id INTEGER REFERENCES fluxo_categorias(id),
            criado_em    TEXT DEFAULT (datetime('now','localtime'))
        );
    ''')
    # migration: cliente_id em fluxo_entradas
    try:
        db.execute('ALTER TABLE fluxo_entradas ADD COLUMN cliente_id INTEGER REFERENCES fluxo_clientes(id)')
        db.commit()
    except Exception:
        pass
    # clientes padrão
    for nome in ['Cris', 'Amaro', 'Izabel', 'Portugues']:
        exists = db.execute('SELECT 1 FROM fluxo_clientes WHERE nome=?', (nome,)).fetchone()
        if not exists:
            db.execute('INSERT INTO fluxo_clientes (nome) VALUES (?)', (nome,))
    db.commit()
    movimentos.preparar(db)  # histórico de entradas e saídas do estoque
    db.close()

def _recalcular_historico_fichas(db, insumo_id):
    """Grava histórico de custo de todas as fichas afetadas por mudança de preço de um insumo."""
    from datetime import datetime as _dt
    now = _dt.now().strftime('%Y-%m-%d %H:%M:%S')
    produtos = db.execute('SELECT DISTINCT produto_id FROM ficha_tecnica WHERE insumo_id=?', (insumo_id,)).fetchall()
    for row in produtos:
        pid = row[0]
        custo_novo, ok = custo_produto(pid)
        if not ok:
            continue
        custo_novo = round(custo_novo, 6)
        ultimo = db.execute('SELECT custo_novo FROM historico_custo_fichas WHERE produto_id=? ORDER BY id DESC LIMIT 1', (pid,)).fetchone()
        custo_ant = ultimo[0] if ultimo else None
        if custo_ant != custo_novo:
            db.execute('INSERT INTO historico_custo_fichas (produto_id, custo_anterior, custo_novo, data_registro) VALUES (?,?,?,?)',
                       (pid, custo_ant, custo_novo, now))

def custo_produto(produto_id, _visited=None):
    """Calcula custo total de um produto. Suporta insumos vinculados a fichas técnicas."""
    if _visited is None:
        _visited = set()
    if produto_id in _visited:
        return 0.0, False  # ciclo detectado
    _visited = _visited | {produto_id}

    db = get_db()
    rows = db.execute('''
        SELECT ft.quantidade,
               i.preco_compra, i.fator_conversao,
               i.produto_vinculado_id,
               p2.rendimento AS rend_vinc,
               COALESCE(ft.aproveitamento, 100) AS aproveitamento
        FROM ficha_tecnica ft
        JOIN insumos i ON i.id = ft.insumo_id
        LEFT JOIN produtos p2 ON p2.id = i.produto_vinculado_id
        WHERE ft.produto_id = ?''', (produto_id,)).fetchall()
    db.close()

    total, incompleto = 0.0, False
    for r in rows:
        aprov = (r['aproveitamento'] or 100) / 100
        if r['produto_vinculado_id']:
            sub, sub_ok = custo_produto(r['produto_vinculado_id'], _visited)
            if sub_ok:
                rend = r['rend_vinc'] or 1
                total += r['quantidade'] / aprov * (sub / rend) / r['fator_conversao']
            else:
                incompleto = True
        elif r['preco_compra'] is not None:
            total += r['quantidade'] / aprov * (r['preco_compra'] / r['fator_conversao'])
        else:
            incompleto = True
    return total, not incompleto

# ── Diagnóstico temporário ──────────────────────────────────
@app.route('/debug-schema')
def debug_schema():
    import traceback as _tb
    db = get_db()
    tables = {}
    all_tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    tables['_all_tables'] = all_tables
    for t in ['requisicoes','requisicao_itens','insumos','registro_itens','nf_entradas','nf_itens','pedidos','ep_fornecedores','ep_lancamentos']:
        try:
            cols = [r[1] for r in db.execute(f'PRAGMA table_info({t})').fetchall()]
            tables[t] = cols
        except Exception as e:
            tables[t] = str(e)
    # Simula o POST para capturar o erro
    try:
        db.execute('INSERT INTO requisicoes (data, status, observacao, nf_origem_id) VALUES (?,?,?,?)',
                   ('2026-09-16', 'aberto', None, None))
        req_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        db.execute('DELETE FROM requisicoes WHERE id=?', (req_id,))
        tables['_insert_test'] = 'OK'
    except Exception as e:
        tables['_insert_test'] = str(e)
    # Testa query de pedidos
    try:
        rows = db.execute('''SELECT p.*, f.nome AS fornecedor_nome
            FROM pedidos p JOIN ep_fornecedores f ON f.id = p.fornecedor_id
            ORDER BY p.status ASC, p.data_prevista ASC''').fetchall()
        tables['_pedidos_query'] = f'OK — {len(rows)} rows'
    except Exception as e:
        tables['_pedidos_query'] = str(e)
    db.close()
    return jsonify(tables)

# ── Dashboard ───────────────────────────────────────────────
@app.route('/')
def index():
    db = get_db()
    n_ins  = db.execute('SELECT COUNT(*) FROM insumos').fetchone()[0]
    n_prod = db.execute('SELECT COUNT(*) FROM produtos').fetchone()[0]
    s_prec = db.execute('SELECT COUNT(*) FROM insumos WHERE preco_compra IS NULL AND produto_vinculado_id IS NULL').fetchone()[0]
    prods  = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    cats_count = db.execute('''SELECT COALESCE(categoria,'Sem categoria') as cat, COUNT(*) as n
                               FROM produtos GROUP BY cat ORDER BY cat''').fetchall()
    db.close()
    cards = [{'id': p['id'], 'nome': p['nome'], 'descricao': p['descricao'],
              **dict(zip(['custo','completo'], custo_produto(p['id'])))} for p in prods]
    cat_map = {nome: cls for nome, cls in CATEGORIAS}
    return render_template('index.html', n_ins=n_ins, n_prod=n_prod, s_prec=s_prec, cards=cards, cats_count=cats_count, cat_map=cat_map)

# ── Insumos ──────────────────────────────────────────────────
@app.route('/insumos/sem-uso')
def insumos_sem_uso():
    db = get_db()
    rows = db.execute('''
        SELECT i.* FROM insumos i
        WHERE i.id NOT IN (SELECT DISTINCT insumo_id FROM ficha_tecnica)
        ORDER BY i.nome
    ''').fetchall()
    db.close()
    return render_template('insumos_sem_uso.html', insumos=rows)

@app.route('/insumos')
def insumos_lista():
    db = get_db()
    rows = db.execute('SELECT * FROM insumos ORDER BY nome').fetchall()
    hist_rows = db.execute('''
        SELECT h.insumo_id, h.preco_anterior, h.preco_novo, h.data_registro
        FROM historico_precos h
        WHERE h.id = (SELECT MAX(id) FROM historico_precos h2 WHERE h2.insumo_id = h.insumo_id)
    ''').fetchall()
    mudancas = {r['insumo_id']: dict(r) for r in hist_rows}
    db.close()
    sem_preco_ids = {r['id'] for r in rows if not r['preco_compra'] and not r['produto_vinculado_id']}
    categorias_lista = [
        'Carnes e proteínas', 'Atum', 'Confeitaria', 'Descartáveis', 'Embalagens',
        'Etiquetas', 'Frutas, verduras e legumes', 'Grãos, cereais e massas',
        'Laticínios, Frios', 'Molhos', 'Molhos e temperos', 'Pães', 'Preparos',
    ]
    return render_template('insumos_lista.html', insumos=rows, sem_preco_ids=sem_preco_ids,
                           mudancas=mudancas, categorias_lista=categorias_lista,
                           cats1_lista=CATS1_INSUMO)

def _parse_insumo_form(d):
    nome  = d['nome'].strip()
    uc    = d['unidade_compra'].strip()
    uu    = d['unidade_uso'].strip()
    preco = float(d['preco_compra']) if d.get('preco_compra','').strip() else None
    qtd_emb  = float(d['qtd_por_embalagem']) if d.get('qtd_por_embalagem','').strip() else None
    unid_emb = d.get('unid_embalagem','').strip() or None
    vinc = int(d['produto_vinculado_id']) if d.get('produto_vinculado_id','').strip() else None
    fornecedor = d.get('fornecedor','').strip() or None
    categoria  = d.get('categoria','').strip() or None
    perda_str = d.get('perda','').strip()
    if perda_str:
        aproveitamento = max(1.0, min(100.0, 100.0 - float(perda_str)))
    else:
        aproveitamento = 100.0

    qmin_str = (d.get('qtd_minima_compra') or '').strip().replace(',', '.')
    qtd_min = float(qmin_str) if qmin_str and float(qmin_str) > 0 else None
    unid_min = (d.get('unid_minima_compra') or '').strip() or uc
    if not qtd_min:
        unid_min = None

    user_fator = float(d.get('fator_conversao') or 0)
    if qtd_emb and unid_emb:
        cf = conv_factor(unid_emb, uu)
        auto_fator = qtd_emb * cf if cf else None
        fator = user_fator if user_fator > 0 else (auto_fator or 1)
    else:
        fator = user_fator if user_fator > 0 else 1

    return nome, uc, preco, uu, fator, qtd_emb, unid_emb, vinc, fornecedor, aproveitamento, categoria, qtd_min, unid_min

@app.route('/insumos/conversao', methods=['POST'])
def insumo_conv_preview():
    """AJAX: return calculated fator and preco_uso for live preview."""
    d = request.json
    qtd  = float(d.get('qtd') or 0)
    ue   = d.get('ue', '')
    uu   = d.get('uu', '')
    preco = float(d.get('preco') or 0)
    cf = conv_factor(ue, uu)
    if cf and qtd:
        fator = qtd * cf
        pu = preco / fator if fator else None
        return jsonify(fator=fator, preco_uso=pu, cf=cf, ok=True)
    return jsonify(ok=False, cf=cf)

def _get_produtos_para_vincular():
    db = get_db()
    prods = db.execute('SELECT id, nome FROM produtos ORDER BY nome').fetchall()
    db.close()
    return prods

@app.route('/insumos/novo', methods=['GET','POST'])
def insumo_novo():
    if request.method == 'POST':
        nome, uc, preco, uu, fator, qtd_emb, unid_emb, vinc, fornecedor, aproveitamento, categoria, qtd_min, unid_min = _parse_insumo_form(request.form)
        db = get_db()
        db.execute('''INSERT INTO insumos
                      (nome,unidade_compra,preco_compra,unidade_uso,fator_conversao,
                       qtd_por_embalagem,unid_embalagem,produto_vinculado_id,fornecedor,aproveitamento,categoria,
                       qtd_minima_compra,unid_minima_compra)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (nome, uc, preco, uu, fator, qtd_emb, unid_emb, vinc, fornecedor, aproveitamento, categoria, qtd_min, unid_min))
        db.commit(); db.close()
        flash(f'Insumo "{nome}" cadastrado.', 'success')
        return redirect(url_for('insumos_lista'))
    return render_template('insumo_form.html', ins=None, CONV=CONV,
                           produtos=_get_produtos_para_vincular())

@app.route('/insumos/<int:id>/editar', methods=['GET','POST'])
def insumo_editar(id):
    db = get_db()
    ins = db.execute('SELECT * FROM insumos WHERE id=?', (id,)).fetchone()
    if request.method == 'POST':
        nome, uc, preco, uu, fator, qtd_emb, unid_emb, vinc, fornecedor, aproveitamento, categoria, qtd_min, unid_min = _parse_insumo_form(request.form)
        preco_antigo = ins['preco_compra']
        fator_antigo = ins['fator_conversao'] or 1
        db.execute('''UPDATE insumos
                      SET nome=?,unidade_compra=?,preco_compra=?,unidade_uso=?,
                          fator_conversao=?,qtd_por_embalagem=?,unid_embalagem=?,
                          produto_vinculado_id=?,fornecedor=?,aproveitamento=?,categoria=?,
                          qtd_minima_compra=?,unid_minima_compra=?
                      WHERE id=?''',
                   (nome, uc, preco, uu, fator, qtd_emb, unid_emb, vinc, fornecedor, aproveitamento, categoria, qtd_min, unid_min, id))
        unit_ant = (preco_antigo or 0) / fator_antigo
        unit_novo = (preco or 0) / (fator or 1)
        if round(unit_ant, 6) != round(unit_novo, 6):
            db.execute("INSERT INTO historico_precos (insumo_id, preco_anterior, preco_novo, data_registro) VALUES (?,?,?,datetime('now','localtime'))",
                       (id, unit_ant, unit_novo))
            _recalcular_historico_fichas(db, id)
        db.commit(); db.close()
        flash('Insumo atualizado.', 'success')
        return redirect(url_for('insumos_lista'))
    outros = db.execute('SELECT * FROM insumo_fornecedores WHERE insumo_id=? ORDER BY fornecedor', (id,)).fetchall()
    db.close()
    return render_template('insumo_form.html', ins=ins, CONV=CONV,
                           produtos=_get_produtos_para_vincular(),
                           outros_fornecedores=outros,
                           hoje=(datetime.utcnow() - timedelta(hours=3)).strftime('%Y-%m-%d'))


_SQL_PRECO_FORNECEDOR = ('INSERT INTO insumo_fornecedores (insumo_id, fornecedor, preco, data_compra) VALUES (?,?,?,?) '
                         'ON CONFLICT(insumo_id, fornecedor) DO UPDATE SET preco=excluded.preco, data_compra=excluded.data_compra')


@app.route('/insumos/<int:id>/fornecedores', methods=['POST'])
def insumo_fornecedor_salvar(id):
    """Registra o preco pago a um fornecedor que nao e o principal."""
    nome = (request.form.get('fornecedor') or '').strip()
    texto = (request.form.get('preco') or '').strip().replace(',', '.')
    data_compra = (request.form.get('data_compra') or '').strip() or None
    try:
        preco = float(texto)
    except ValueError:
        preco = 0
    db = get_db()
    ins = db.execute('SELECT fornecedor FROM insumos WHERE id=?', (id,)).fetchone()
    if not ins:
        db.close()
        return redirect(url_for('insumos_lista'))
    if not nome or not preco > 0:
        flash('Informe o fornecedor e o preço.', 'danger')
    elif nome.casefold() == (ins['fornecedor'] or '').strip().casefold():
        flash(f'"{nome}" é o fornecedor principal. Altere o preço no campo de cima.', 'warning')
    else:
        db.execute(_SQL_PRECO_FORNECEDOR, (id, nome, preco, data_compra))
        db.commit()
        flash(f'Preço de {nome} registrado.', 'success')
    db.close()
    return redirect(url_for('insumo_editar', id=id))


@app.route('/insumos/<int:id>/fornecedores/<int:fid>/principal', methods=['POST'])
def insumo_fornecedor_principal(id, fid):
    """Troca o principal; o anterior vai para a lista de outros fornecedores."""
    db = get_db()
    novo = db.execute('SELECT * FROM insumo_fornecedores WHERE id=? AND insumo_id=?', (fid, id)).fetchone()
    ins = db.execute('SELECT fornecedor, preco_compra, fator_conversao FROM insumos WHERE id=?', (id,)).fetchone()
    if novo and ins:
        db.execute('DELETE FROM insumo_fornecedores WHERE id=?', (fid,))
        if ins['preco_compra']:
            db.execute(_SQL_PRECO_FORNECEDOR,
                       (id, (ins['fornecedor'] or '').strip() or 'Não informado', ins['preco_compra'], None))
        db.execute('UPDATE insumos SET fornecedor=?, preco_compra=? WHERE id=?', (novo['fornecedor'], novo['preco'], id))
        if ins['preco_compra'] != novo['preco']:
            fator = ins['fator_conversao'] or 1
            db.execute("INSERT INTO historico_precos (insumo_id, preco_anterior, preco_novo, data_registro) VALUES (?,?,?,datetime('now','localtime'))",
                       (id, (ins['preco_compra'] or 0) / fator, novo['preco'] / fator))
            _recalcular_historico_fichas(db, id)
        db.commit()
        flash(f'{novo["fornecedor"]} agora é o fornecedor principal.', 'success')
    db.close()
    return redirect(url_for('insumo_editar', id=id))


@app.route('/insumos/<int:id>/fornecedores/<int:fid>/excluir', methods=['POST'])
def insumo_fornecedor_excluir(id, fid):
    db = get_db()
    db.execute('DELETE FROM insumo_fornecedores WHERE id=? AND insumo_id=?', (fid, id))
    db.commit(); db.close()
    flash('Preço removido.', 'success')
    return redirect(url_for('insumo_editar', id=id))

@app.route('/insumos/<int:id>/preco', methods=['POST'])
def insumo_preco(id):
    val = request.json.get('preco', '')
    p = float(val) if str(val).strip() not in ('', 'null', 'None') else None
    db = get_db()
    antigo = db.execute('SELECT preco_compra, fator_conversao FROM insumos WHERE id=?', (id,)).fetchone()
    db.execute('UPDATE insumos SET preco_compra=? WHERE id=?', (p, id))
    if antigo and antigo['preco_compra'] != p:
        fator = antigo['fator_conversao'] or 1
        db.execute("INSERT INTO historico_precos (insumo_id, preco_anterior, preco_novo, data_registro) VALUES (?,?,?,datetime('now','localtime'))",
                   (id, (antigo['preco_compra'] or 0) / fator, (p or 0) / fator))
        _recalcular_historico_fichas(db, id)
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/insumos/<int:id>/historico')
def insumo_historico(id):
    db = get_db()
    nome = db.execute('SELECT nome FROM insumos WHERE id=?', (id,)).fetchone()
    hist = db.execute('''
        SELECT preco_anterior, preco_novo, data_registro
        FROM historico_precos WHERE insumo_id=? ORDER BY id ASC
    ''', (id,)).fetchall()
    db.close()
    return jsonify(nome=nome['nome'] if nome else '', historico=[dict(r) for r in hist])

@app.route('/insumos/<int:id>/estoque', methods=['POST'])
def insumo_estoque(id):
    val = request.json.get('estoque', 0)
    v = float(val) if str(val).strip() not in ('', 'null', 'None') else 0.0
    db = get_db()
    db.execute('UPDATE insumos SET estoque_atual=? WHERE id=?', (v, id))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/insumos/<int:id>/estoque_central', methods=['POST'])
def insumo_estoque_central(id):
    val = request.json.get('estoque', 0)
    v = float(val) if str(val).strip() not in ('', 'null', 'None') else 0.0
    db = get_db()
    db.execute('UPDATE insumos SET estoque_central=? WHERE id=?', (v, id))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/insumos/<int:id>/estoque_minimo', methods=['POST'])
def insumo_estoque_minimo(id):
    val = request.json.get('estoque_minimo', 0)
    v = float(val) if str(val).strip() not in ('', 'null', 'None') else 0.0
    db = get_db()
    db.execute('UPDATE insumos SET estoque_minimo=? WHERE id=?', (v, id))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/insumos/<int:id>/cat1', methods=['POST'])
def insumo_cat1(id):
    cat1 = (request.json or {}).get('cat1') or None
    if cat1 is not None and cat1 not in CATS1_INSUMO:
        return jsonify({'ok': False, 'erro': 'Cat 1 inválida'}), 400
    db = get_db()
    db.execute('UPDATE insumos SET cat1=? WHERE id=?', (cat1, id))
    db.commit()
    db.close()
    return jsonify({'ok': True})

@app.route('/insumos/<int:id>/categoria', methods=['POST'])
def insumo_categoria(id):
    data = request.json or {}
    cat = data.get('categoria') or None
    db = get_db()
    db.execute('UPDATE insumos SET categoria=? WHERE id=?', (cat, id))
    db.commit()
    db.close()
    return jsonify({'ok': True})

@app.route('/insumos/<int:id>/uso')
def insumo_uso(id):
    db = get_db()
    rows = db.execute('''
        SELECT p.nome, p.categoria, ft.quantidade, i.unidade_uso
        FROM ficha_tecnica ft
        JOIN produtos p ON p.id = ft.produto_id
        JOIN insumos i ON i.id = ft.insumo_id
        WHERE ft.insumo_id = ?
        ORDER BY p.nome
    ''', (id,)).fetchall()
    db.close()
    return jsonify([{'produto': r['nome'], 'categoria': r['categoria'] or '—',
                     'quantidade': r['quantidade'], 'unidade': r['unidade_uso']} for r in rows])

@app.route('/insumos/<int:id>/excluir', methods=['POST'])
def insumo_excluir(id):
    db = get_db()
    uso = db.execute('SELECT COUNT(*) FROM ficha_tecnica WHERE insumo_id=?', (id,)).fetchone()[0]
    next_url = request.form.get('next') or url_for('insumos_lista')
    if uso:
        db.close()
        flash('Insumo em uso em fichas técnicas — não pode ser excluído.', 'danger')
        return redirect(next_url)
    nome = db.execute('SELECT nome FROM insumos WHERE id=?', (id,)).fetchone()['nome']
    db.execute('DELETE FROM insumos WHERE id=?', (id,))
    db.commit(); db.close()
    flash(f'"{nome}" excluído.', 'success')
    return redirect(next_url)

@app.route('/insumos/evolucao-precos')
def insumos_evolucao_precos():
    db = get_db()
    records = db.execute('''
        SELECT h.insumo_id, i.nome insumo_nome, i.unidade_compra,
               h.preco_anterior, h.preco_novo,
               date(h.data_registro) data_dia
        FROM historico_precos h
        JOIN insumos i ON i.id = h.insumo_id
        WHERE h.preco_anterior IS NOT NULL
        ORDER BY h.insumo_id, h.id
    ''').fetchall()
    db.close()

    dates = sorted(set(r['data_dia'] for r in records))

    by_id = {}
    for r in records:
        iid = r['insumo_id']
        if iid not in by_id:
            by_id[iid] = {'nome': r['insumo_nome'], 'unidade': r['unidade_compra'] or '',
                          'inicial': r['preco_anterior'], 'por_data': {}}
        by_id[iid]['por_data'][r['data_dia']] = r['preco_novo']

    for iid, d in by_id.items():
        ultimo = d['inicial']
        for dt in dates:
            if dt not in d['por_data']:
                d['por_data'][dt] = ultimo
            else:
                ultimo = d['por_data'][dt]
        d['atual'] = d['por_data'][dates[-1]] if dates else d['inicial']
        d['var_abs'] = d['atual'] - d['inicial']
        d['var_pct'] = (d['var_abs'] / d['inicial'] * 100) if d['inicial'] else 0
        spark = [d['inicial']] + [d['por_data'][dt] for dt in dates]
        d['spark_vals'] = ','.join(str(round(v, 6)) for v in spark)

    insumos = sorted(by_id.values(), key=lambda x: abs(x['var_pct']), reverse=True)
    return render_template('evolucao_insumos.html', insumos=insumos, dates=dates)

# ── Fichas Técnicas ──────────────────────────────────────────
@app.route('/fichas/evolucao-custos')
def fichas_evolucao_custos():
    db = get_db()
    records = db.execute('''
        SELECT hcf.produto_id, p.nome produto_nome, p.categoria,
               hcf.custo_anterior, hcf.custo_novo,
               date(hcf.data_registro) data_dia
        FROM historico_custo_fichas hcf
        JOIN produtos p ON p.id = hcf.produto_id
        WHERE hcf.custo_anterior IS NOT NULL
        ORDER BY hcf.produto_id, hcf.id
    ''').fetchall()
    db.close()

    dates = sorted(set(r['data_dia'] for r in records))

    by_pid = {}
    for r in records:
        pid = r['produto_id']
        if pid not in by_pid:
            by_pid[pid] = {'nome': r['produto_nome'], 'categoria': r['categoria'] or '',
                           'inicial': r['custo_anterior'], 'por_data': {}}
        by_pid[pid]['por_data'][r['data_dia']] = r['custo_novo']

    # Preenche datas ausentes com último custo conhecido
    for pid, d in by_pid.items():
        ultimo = d['inicial']
        for dt in dates:
            if dt not in d['por_data']:
                d['por_data'][dt] = ultimo
            else:
                ultimo = d['por_data'][dt]
        d['atual'] = d['por_data'][dates[-1]] if dates else d['inicial']
        d['var_abs'] = d['atual'] - d['inicial']
        d['var_pct'] = (d['var_abs'] / d['inicial'] * 100) if d['inicial'] else 0
        # Pré-computa valores para sparkline: inicial + custo em cada data
        spark = [d['inicial']] + [d['por_data'][dt] for dt in dates]
        d['spark_vals'] = ','.join(str(round(v, 6)) for v in spark)

    produtos = sorted(by_pid.values(), key=lambda x: abs(x['var_pct']), reverse=True)
    return render_template('evolucao_custos.html', produtos=produtos, dates=dates)

@app.route('/fichas/<int:id>/revisao', methods=['POST'])
def ficha_revisao(id):
    status = request.json.get('status', 'nao_revisada')
    if status not in ('nao_revisada', 'em_revisao', 'revisada'):
        return jsonify(ok=False), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    data_revisao = now if status == 'revisada' else None
    db = get_db()
    db.execute('UPDATE produtos SET status_revisao=?, data_revisao=? WHERE id=?', (status, data_revisao, id))
    db.commit(); db.close()
    return jsonify(ok=True, status=status, data_revisao=data_revisao)

@app.route('/fichas/<int:id>/revisao-custo', methods=['POST'])
def ficha_revisao_custo(id):
    status = request.json.get('status', 'nao_revisado')
    if status not in ('nao_revisado', 'em_revisao', 'revisado'):
        return jsonify(ok=False), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    data_revisao_custo = now if status == 'revisado' else None
    db = get_db()
    db.execute('UPDATE produtos SET status_revisao_custo=?, data_revisao_custo=? WHERE id=?', (status, data_revisao_custo, id))
    db.commit(); db.close()
    return jsonify(ok=True, status=status, data_revisao_custo=data_revisao_custo)

@app.route('/insumos/<int:id>/revisao-custo', methods=['POST'])
def insumo_revisao_custo(id):
    status = request.json.get('status', 'nao_revisado')
    if status not in ('nao_revisado', 'em_revisao', 'revisado'):
        return jsonify(ok=False), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    data_revisao_custo = now if status == 'revisado' else None
    db = get_db()
    db.execute('UPDATE insumos SET status_revisao_custo=?, data_revisao_custo=? WHERE id=?', (status, data_revisao_custo, id))
    db.commit(); db.close()
    return jsonify(ok=True, status=status, data_revisao_custo=data_revisao_custo)

@app.route('/insumos/<int:id>/observacao', methods=['POST'])
def insumo_observacao(id):
    obs = request.json.get('observacao', '').strip()
    db = get_db()
    db.execute('UPDATE insumos SET observacao=? WHERE id=?', (obs or None, id))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/fichas/<int:id>/observacao', methods=['POST'])
def ficha_observacao(id):
    obs = request.json.get('observacao', '').strip()
    db = get_db()
    db.execute('UPDATE produtos SET observacao=? WHERE id=?', (obs or None, id))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/insumos/<int:id>/revisao-nome', methods=['POST'])
def insumo_revisao_nome(id):
    status = request.json.get('status', 'nao_revisado')
    if status not in ('nao_revisado', 'em_revisao', 'revisado'):
        return jsonify(ok=False), 400
    db = get_db()
    db.execute('UPDATE insumos SET status_revisao_nome=? WHERE id=?', (status, id))
    db.commit(); db.close()
    return jsonify(ok=True, status=status)

@app.route('/insumos/<int:id>/revisao-fp', methods=['POST'])
def insumo_revisao_fp(id):
    status = request.json.get('status', 'nao_revisado')
    if status not in ('nao_revisado', 'em_revisao', 'revisado'):
        return jsonify(ok=False), 400
    db = get_db()
    db.execute('UPDATE insumos SET status_revisao_fp=? WHERE id=?', (status, id))
    db.commit(); db.close()
    return jsonify(ok=True, status=status)

@app.route('/fichas/<int:id>/historico-custo')
def ficha_historico_custo(id):
    db = get_db()
    nome = db.execute('SELECT nome FROM produtos WHERE id=?', (id,)).fetchone()
    hist = db.execute('SELECT custo_anterior, custo_novo, data_registro FROM historico_custo_fichas WHERE produto_id=? ORDER BY id ASC', (id,)).fetchall()
    db.close()
    return jsonify(nome=nome['nome'] if nome else '', historico=[dict(r) for r in hist])

@app.route('/fichas')
def fichas_lista():
    db = get_db()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    hist_rows = db.execute('''
        SELECT h.produto_id, h.custo_anterior, h.custo_novo, h.data_registro
        FROM historico_custo_fichas h
        WHERE h.id = (SELECT MAX(id) FROM historico_custo_fichas h2 WHERE h2.produto_id = h.produto_id)
    ''').fetchall()
    mudancas_custo = {r['produto_id']: dict(r) for r in hist_rows}
    # Custo revisão: calculado a partir do status dos insumos de cada ficha
    rev_rows = db.execute('''
        SELECT ft.produto_id,
               SUM(CASE WHEN COALESCE(i.status_revisao_custo,'nao_revisado')='revisado' THEN 1 ELSE 0 END) AS revisados,
               COUNT(*) AS total
        FROM ficha_tecnica ft JOIN insumos i ON i.id = ft.insumo_id
        GROUP BY ft.produto_id
    ''').fetchall()
    custo_revisao_map = {}
    for rr in rev_rows:
        if rr['total'] == 0 or rr['revisados'] == 0:
            custo_revisao_map[rr['produto_id']] = 'nao_revisado'
        elif rr['revisados'] == rr['total']:
            custo_revisao_map[rr['produto_id']] = 'revisado'
        else:
            custo_revisao_map[rr['produto_id']] = 'incompleta'
    db.close()
    resultado = [{'p': p, **dict(zip(['custo','completo'], custo_produto(p['id'])))} for p in prods]
    for r in resultado:
        r['custo_revisao'] = custo_revisao_map.get(r['p']['id'], 'nao_revisado')
    cat_map = {nome: cls for nome, cls in CATEGORIAS}
    total_custo = sum(r['custo'] for r in resultado if r['completo'])
    n_completos = sum(1 for r in resultado if r['completo'])
    return render_template('fichas_lista.html', resultado=resultado, categorias=CATEGORIAS, cat_map=cat_map,
                           total_custo=total_custo, n_completos=n_completos, mudancas_custo=mudancas_custo)

@app.route('/fichas/<int:id>/toggle-ativo', methods=['POST'])
def ficha_toggle_ativo(id):
    db = get_db()
    prod = db.execute('SELECT ativo FROM produtos WHERE id=?', (id,)).fetchone()
    novo = 0 if (prod['ativo'] if prod['ativo'] is not None else 1) else 1
    db.execute('UPDATE produtos SET ativo=? WHERE id=?', (novo, id))
    db.commit()
    db.close()
    from flask import jsonify
    return jsonify({'ativo': novo})

@app.route('/fichas/<int:id>/categoria', methods=['POST'])
def ficha_set_categoria(id):
    cat = request.json.get('categoria', '').strip() or None
    db = get_db()
    db.execute('UPDATE produtos SET categoria=? WHERE id=?', (cat, id))
    db.commit(); db.close()
    return jsonify({'ok': True, 'categoria': cat})

@app.route('/fichas/<int:id>')
def ficha_ver(id):
    db = get_db()
    prod = db.execute('SELECT * FROM produtos WHERE id=?', (id,)).fetchone()
    if not prod:
        db.close(); return redirect(url_for('fichas_lista'))
    items = db.execute('''
        SELECT ft.id ft_id, ft.quantidade, i.id ins_id, i.nome ins_nome,
               i.unidade_uso, i.preco_compra, i.fator_conversao,
               i.produto_vinculado_id, p2.nome as nome_vinc, p2.rendimento as rend_vinc,
               i.status_revisao_custo, i.data_revisao_custo,
               COALESCE(ft.aproveitamento, 100) AS aproveitamento
        FROM ficha_tecnica ft
        JOIN insumos i ON i.id=ft.insumo_id
        LEFT JOIN produtos p2 ON p2.id = i.produto_vinculado_id
        WHERE ft.produto_id=? ORDER BY i.nome''', (id,)).fetchall()
    db.close()
    total, incompleto = 0.0, False
    itens = []
    for it in items:
        c = None
        origem = 'preco'
        aprov = (it['aproveitamento'] or 100) / 100
        qtd_compra = it['quantidade'] / aprov
        if it['produto_vinculado_id']:
            sub, sub_ok = custo_produto(it['produto_vinculado_id'])
            if sub_ok:
                rend = it['rend_vinc'] or 1
                c = qtd_compra * (sub / rend) / it['fator_conversao']
                total += c
                origem = 'ficha'
            else:
                incompleto = True
        elif it['preco_compra'] is not None:
            c = qtd_compra * it['preco_compra'] / it['fator_conversao']
            total += c
        else:
            incompleto = True
        itens.append({**dict(it), 'custo': c, 'origem': origem, 'qtd_compra': qtd_compra})
    cat_map = {nome: cls for nome, cls in CATEGORIAS}
    return render_template('ficha_ver.html', prod=prod, itens=itens, total=total, incompleto=incompleto, cat_map=cat_map)

@app.route('/fichas/novo', methods=['GET','POST'])
def ficha_nova():
    if request.method == 'POST':
        d = request.form
        db = get_db()
        vref = d.get('valor_referencia','').strip()
        vref = float(vref) if vref else None
        db.execute('INSERT INTO produtos (nome,descricao,rendimento,unidade_rendimento,categoria,valor_referencia) VALUES(?,?,?,?,?,?)',
                   (d['nome'].strip(), d.get('descricao','').strip(),
                    float(d.get('rendimento') or 1), d.get('unidade_rendimento','un'),
                    d.get('categoria','').strip() or None, vref))
        pid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        db.commit(); db.close()
        flash('Produto criado. Adicione os ingredientes.', 'success')
        return redirect(url_for('ficha_editar', id=pid))
    return render_template('ficha_form_produto.html', prod=None, categorias=CATEGORIAS)

@app.route('/fichas/<int:id>/editar', methods=['GET','POST'])
def ficha_editar(id):
    db = get_db()
    prod = db.execute('SELECT * FROM produtos WHERE id=?', (id,)).fetchone()
    if not prod:
        db.close(); return redirect(url_for('fichas_lista'))
    if request.method == 'POST':
        d = request.form
        vref = d.get('valor_referencia','').strip()
        vref = float(vref) if vref else None
        novo_nome = d['nome'].strip()
        db.execute('UPDATE produtos SET nome=?,descricao=?,rendimento=?,unidade_rendimento=?,categoria=?,valor_referencia=? WHERE id=?',
                   (novo_nome, d.get('descricao','').strip(),
                    float(d.get('rendimento') or 1), d.get('unidade_rendimento','un'),
                    d.get('categoria','').strip() or None, vref, id))
        # Sincroniza nome e unidade do insumo vinculado a este produto
        unid = d.get('unidade_rendimento', 'un')
        db.execute('UPDATE insumos SET nome=?, unidade_uso=?, unidade_compra=? WHERE produto_vinculado_id=?',
                   (novo_nome, unid, unid, id))
        db.commit()
        flash('Produto atualizado.', 'success')
        prod = db.execute('SELECT * FROM produtos WHERE id=?', (id,)).fetchone()
    items = db.execute('''
        SELECT ft.id ft_id, ft.quantidade, ft.aproveitamento,
               i.id ins_id, i.nome ins_nome, i.unidade_uso,
               i.produto_vinculado_id, i.preco_compra, i.fator_conversao,
               p2.rendimento AS rend_vinc
        FROM ficha_tecnica ft JOIN insumos i ON i.id=ft.insumo_id
        LEFT JOIN produtos p2 ON p2.id = i.produto_vinculado_id
        WHERE ft.produto_id=? ORDER BY i.nome''', (id,)).fetchall()
    todos = db.execute('SELECT id, nome, unidade_uso FROM insumos ORDER BY nome').fetchall()
    produtos_lista = db.execute('SELECT id, nome, unidade_rendimento FROM produtos WHERE id != ? ORDER BY nome', (id,)).fetchall()
    db.close()
    # Custo por ingrediente
    custos_items = []
    for it in items:
        aprov = (it['aproveitamento'] or 100) / 100
        qtd_compra = it['quantidade'] / aprov
        if it['produto_vinculado_id']:
            sub, ok = custo_produto(it['produto_vinculado_id'])
            rend = it['rend_vinc'] or 1
            c = qtd_compra * (sub / rend) / (it['fator_conversao'] or 1) if ok else None
        elif it['preco_compra'] is not None:
            c = qtd_compra * it['preco_compra'] / (it['fator_conversao'] or 1)
        else:
            c = None
        custos_items.append(c)
    custo_total, custo_completo = custo_produto(id)
    return render_template('ficha_editar.html', prod=prod, items=items, todos=todos,
                           categorias=CATEGORIAS, custos_items=custos_items,
                           custo_total=custo_total, custo_completo=custo_completo,
                           produtos_lista=produtos_lista)

@app.route('/fichas/<int:id>/ingrediente/add', methods=['POST'])
def ficha_add_ing(id):
    ins_id = int(request.form['insumo_id'])
    qty    = float(request.form['quantidade'])
    db = get_db()
    ex = db.execute('SELECT id FROM ficha_tecnica WHERE produto_id=? AND insumo_id=?', (id, ins_id)).fetchone()
    if ex:
        db.execute('UPDATE ficha_tecnica SET quantidade=? WHERE id=?', (qty, ex['id']))
    else:
        db.execute('INSERT INTO ficha_tecnica (produto_id,insumo_id,quantidade) VALUES(?,?,?)', (id, ins_id, qty))
    db.commit(); db.close()
    flash('Ingrediente adicionado.', 'success')
    return redirect(url_for('ficha_editar', id=id))

@app.route('/fichas/<int:id>/subreceita/add', methods=['POST'])
def ficha_add_subreceita(id):
    sub_prod_id = int(request.form['produto_id'])
    qty = float(request.form['quantidade'])
    db = get_db()
    sub_prod = db.execute('SELECT id, nome, unidade_rendimento FROM produtos WHERE id=?', (sub_prod_id,)).fetchone()
    if not sub_prod:
        db.close()
        flash('Sub-receita não encontrada.', 'danger')
        return redirect(url_for('ficha_editar', id=id))
    # Find or create the linking insumo
    ins = db.execute('SELECT id FROM insumos WHERE produto_vinculado_id=?', (sub_prod_id,)).fetchone()
    if ins:
        ins_id = ins['id']
    else:
        uu = sub_prod['unidade_rendimento'] or 'un'
        db.execute('''INSERT INTO insumos (nome, unidade_compra, preco_compra, unidade_uso,
                      fator_conversao, produto_vinculado_id)
                      VALUES(?,?,NULL,?,1,?)''', (sub_prod['nome'], uu, uu, sub_prod_id))
        ins_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    ex = db.execute('SELECT id FROM ficha_tecnica WHERE produto_id=? AND insumo_id=?', (id, ins_id)).fetchone()
    if ex:
        db.execute('UPDATE ficha_tecnica SET quantidade=? WHERE id=?', (qty, ex['id']))
    else:
        db.execute('INSERT INTO ficha_tecnica (produto_id,insumo_id,quantidade) VALUES(?,?,?)', (id, ins_id, qty))
    db.commit(); db.close()
    flash(f'Sub-receita "{sub_prod["nome"]}" adicionada.', 'success')
    return redirect(url_for('ficha_editar', id=id))

@app.route('/fichas/<int:pid>/ingrediente/<int:ft_id>/ajustar', methods=['POST'])
def ficha_ajustar_ing(pid, ft_id):
    try:
        qty = float(request.form['quantidade'])
        aprov_str = request.form.get('aproveitamento', '').strip()
        aprov = float(aprov_str) if aprov_str else None
        if aprov is not None:
            aprov = max(1.0, min(100.0, aprov))
        if qty > 0:
            db = get_db()
            if aprov is not None:
                db.execute('UPDATE ficha_tecnica SET quantidade=?, aproveitamento=? WHERE id=? AND produto_id=?',
                           (qty, aprov, ft_id, pid))
            else:
                db.execute('UPDATE ficha_tecnica SET quantidade=? WHERE id=? AND produto_id=?', (qty, ft_id, pid))
            db.commit(); db.close()
    except Exception:
        pass
    return redirect(url_for('ficha_editar', id=pid))

@app.route('/fichas/<int:pid>/ingrediente/<int:ft_id>/aproveitamento', methods=['POST'])
def ficha_aprov_ing(pid, ft_id):
    from flask import jsonify
    try:
        aprov = float(request.json.get('aproveitamento', 100))
        aprov = max(1.0, min(100.0, aprov))
        db = get_db()
        db.execute('UPDATE ficha_tecnica SET aproveitamento=? WHERE id=? AND produto_id=?', (aprov, ft_id, pid))
        db.commit(); db.close()
        return jsonify(ok=True, aproveitamento=aprov)
    except Exception as e:
        return jsonify(ok=False, erro=str(e)), 400

@app.route('/fichas/<int:pid>/ingrediente/<int:ft_id>/remover', methods=['POST'])
def ficha_rem_ing(pid, ft_id):
    db = get_db()
    db.execute('DELETE FROM ficha_tecnica WHERE id=? AND produto_id=?', (ft_id, pid))
    db.commit(); db.close()
    return redirect(url_for('ficha_editar', id=pid))

@app.route('/fichas/<int:id>/excluir', methods=['POST'])
def ficha_excluir(id):
    db = get_db()
    nome = db.execute('SELECT nome FROM produtos WHERE id=?', (id,)).fetchone()['nome']
    db.execute('DELETE FROM produtos WHERE id=?', (id,))
    db.commit(); db.close()
    flash(f'"{nome}" excluído.', 'success')
    return redirect(url_for('fichas_lista'))

# ── Programação de Produção ──────────────────────────────────
@app.route('/producao', methods=['GET','POST'])
def producao():
    db = get_db()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    db.close()
    custos = {p['id']: dict(zip(['custo','completo'], custo_produto(p['id']))) for p in prods}

    resultado = None
    qtds = {p['id']: 0 for p in prods}

    if request.method == 'POST':
        for p in prods:
            try:
                qtds[p['id']] = float(request.form.get(f'qty_{p["id"]}', 0) or 0)
            except:
                qtds[p['id']] = 0

        db = get_db()
        ins_map = {}

        for p in prods:
            qty = qtds[p['id']]
            if qty <= 0:
                continue
            rend = p['rendimento'] or 1
            _expand_ingredientes(db, p['id'], qty / rend, ins_map)
        db.close()

        lista = []
        _inteiras_prod = {'un','und','unid','pct','pacote','cx','caixa','fardo','saco','bd','bandeja',
                          'dz','duzia','rl','rolo','lt','lata','sc','pt','pote','balde','galão','galao','garrafa','frasco','maço','maco','mc','bisnaga','bisn'}
        for iid, d in sorted(ins_map.items(), key=lambda x: x[1]['nome']):
            estoque = (d.get('estoque_atual') or 0.0) + (d.get('estoque_central') or 0.0)
            qtd_necessaria = max(0.0, d['qtd_uso'] - estoque)
            _qtd = qtd_necessaria / d['fator_conversao']
            if (d['unidade_compra'] or '').lower() in _inteiras_prod:
                _qtd = math.ceil(_qtd)
            valor_compra = (_qtd * d['preco_compra']) if d['preco_compra'] is not None else None
            sobra = _qtd * d['fator_conversao'] - qtd_necessaria
            sobra_valor = (sobra / d['fator_conversao'] * d['preco_compra']) if (sobra > 0 and d['preco_compra'] is not None) else None
            lista.append({**d, 'qtd_necessaria': d['qtd_uso'], 'estoque_disponivel': estoque,
                          'qtd_compra': _qtd, 'valor': valor_compra, 'sobra': sobra, 'sobra_valor': sobra_valor})

        custo_total = sum(i['valor'] for i in lista if i['valor'] is not None)
        sobra_total = sum(i['sobra_valor'] for i in lista if i.get('sobra_valor') is not None)
        resultado = {'lista': lista, 'custo_total': custo_total, 'sobra_total': sobra_total,
                     'falta_preco': any(i['preco_compra'] is None for i in lista)}

    from datetime import date as _date
    cat_map = {nome: cls for nome, cls in CATEGORIAS}
    return render_template('producao.html', prods=prods, qtds=qtds, resultado=resultado,
                           custos=custos, categorias=CATEGORIAS, cat_map=cat_map,
                           hoje=_date.today().isoformat())


@app.route('/producao/salvar', methods=['POST'])
def producao_salvar():
    from datetime import date as _date
    data      = request.form.get('data_producao') or _date.today().isoformat()
    rodada    = request.form.get('rodada') or '1ª Rodada'
    obs       = request.form.get('observacoes') or ''

    db = get_db()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()

    itens = []
    for i, p in enumerate(prods):
        try:
            qty = int(float(request.form.get(f'qty_{p["id"]}', 0) or 0))
        except:
            qty = 0
        if qty > 0:
            itens.append((p['categoria'] or '', p['nome'], qty, i))

    if not itens:
        db.close()
        flash('Informe ao menos uma quantidade antes de salvar.', 'warning')
        return redirect(url_for('producao'))

    # Perecíveis e Pratos viram registros separados
    reg_ids = []
    for tipo in ('pereciveis', 'pratos'):
        grupo = [it for it in itens if _tipo_registro(it[0]) == tipo]
        if not grupo:
            continue
        cur = db.execute(
            'INSERT INTO registros_producao (data, rodada, status, observacoes, tipo) VALUES (?,?,?,?,?)',
            (data, rodada, 'planejado', obs, tipo)
        )
        reg_ids.append(cur.lastrowid)
        for cat, nome, qty, ordem in grupo:
            db.execute(
                'INSERT INTO registro_itens (registro_id, ordem, categoria, produto, qtd_planejada) VALUES (?,?,?,?,?)',
                (cur.lastrowid, ordem, cat, nome, qty)
            )
    db.commit()
    db.close()
    flash(f'Programação salva para {data} — {rodada}!', 'success')
    return redirect(url_for('registro_ver', id=reg_ids[0]))


def _tipo_registro(categoria):
    """Categoria do item → tipo do registro de produção."""
    return 'pratos' if (categoria or '').strip().upper() == 'PRATOS' else 'pereciveis'


def _expand_ingredientes(db, produto_id, scale, ins_map, _visited=None):
    """Expande recursivamente sub-receitas até os insumos base."""
    if _visited is None:
        _visited = set()
    if produto_id in _visited:
        return
    _visited = _visited | {produto_id}

    rows = db.execute('''
        SELECT ft.quantidade,
               COALESCE(i.aproveitamento, 100) AS aproveitamento,
               i.id ins_id, i.nome, i.unidade_uso,
               i.unidade_compra, i.preco_compra, i.fator_conversao,
               i.qtd_por_embalagem, i.unid_embalagem,
               i.produto_vinculado_id,
               COALESCE(i.fornecedor, '') as fornecedor,
               i.cat1, i.categoria,
               COALESCE(i.estoque_atual, 0) as estoque_atual,
               COALESCE(i.estoque_central, 0) as estoque_central,
               p2.rendimento AS rend_vinc
        FROM ficha_tecnica ft JOIN insumos i ON i.id=ft.insumo_id
        LEFT JOIN produtos p2 ON p2.id = i.produto_vinculado_id
        WHERE ft.produto_id=?''', (produto_id,)).fetchall()

    for r in rows:
        aprov = (r['aproveitamento'] or 100) / 100
        if r['produto_vinculado_id']:
            # Sub-receita: calcula escala e expande recursivamente
            rend = r['rend_vinc'] or 1
            fator = r['fator_conversao'] or 1
            sub_scale = scale * r['quantidade'] / fator / rend
            _expand_ingredientes(db, r['produto_vinculado_id'], sub_scale, ins_map, _visited)
        else:
            iid = r['ins_id']
            # divide pelo aproveitamento: se aprov=85%, precisa de qty/0.85 de ingrediente bruto
            qtd_uso = r['quantidade'] * scale / aprov
            if iid not in ins_map:
                qtd_emb = r['qtd_por_embalagem']
                uu      = r['unidade_uso'] or ''
                uemb    = r['unid_embalagem'] or uu
                uc      = r['unidade_compra'] or ''
                fator_c = r['fator_conversao'] or 1
                if qtd_emb:
                    # Mostra o conteúdo exatamente como foi cadastrado (ex.: 4,8 kg/balde),
                    # sem arredondar embalagens fracionadas para inteiro.
                    qtd_fmt = f"{float(qtd_emb):,.3f}".rstrip('0').rstrip('.')
                    qtd_fmt = qtd_fmt.replace(',', 'X').replace('.', ',').replace('X', '.')
                    pkg_info = f"{qtd_fmt} {uemb}/{uc}"
                elif uc and uu and fator_c and fator_c != 1:
                    fator_fmt = f"{float(fator_c):,.3f}".rstrip('0').rstrip('.')
                    fator_fmt = fator_fmt.replace(',', 'X').replace('.', ',').replace('X', '.')
                    pkg_info = f"{fator_fmt} {uu}/{uc}"
                else:
                    pkg_info = ''
                ins_map[iid] = {'nome': r['nome'], 'unidade_uso': uu,
                                'unidade_compra': uc,
                                'preco_compra': r['preco_compra'],
                                'fator_conversao': r['fator_conversao'] or 1,
                                'estoque_atual': r['estoque_atual'],
                                'estoque_central': r['estoque_central'],
                                'pkg_info': pkg_info,
                                'fornecedor': r['fornecedor'] or '',
                                'cat1': r['cat1'] or '',
                                'categoria': r['categoria'] or '',
                                'qtd_uso': 0.0, 'valor': 0.0}
            ins_map[iid]['qtd_uso'] += qtd_uso
            if r['preco_compra'] is not None:
                ins_map[iid]['valor'] += qtd_uso * r['preco_compra'] / (r['fator_conversao'] or 1)


def _match_produto_registro(nome_item, prods):
    """Acha a ficha de um item de registro. Ordem: nome exato, 'Prato <nome>',
    depois busca aproximada — sempre preferindo fichas finais às bases de
    Produção (ex.: 'LOMBO RECHEADO' é o 'Prato Lombo recheado', não a 'Base Lombo Recheado')."""
    import unicodedata as _ud, re as _re
    def norm(s):
        s = _ud.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower().strip()
        return _re.sub(r'\s+', ' ', s)
    key = norm(nome_item)
    if not key:
        return None
    por_id = {p['id']: p for p in prods}
    for alias, pid in REG_ALIASES.items():
        if norm(alias) == key and pid in por_id:
            return por_id[pid]
    def eh_base(p):
        return (p['categoria'] or '') == 'Produção' or norm(p['nome']).startswith('base ')
    # fichas de prato primeiro
    ordem = sorted(prods, key=lambda p: (not norm(p['nome']).startswith('prato '), p['nome']))
    nomes = [(norm(p['nome']), p) for p in ordem]
    for pname, p in nomes:
        if pname == key or pname == 'prato ' + key:
            return p
    # busca aproximada: nunca cai numa base de Produção (ex.: 'Rondelli de queijo e presunto'
    # é o recheio, não o prato) e exige todas as palavras relevantes
    finais = [(n, p) for n, p in nomes if not eh_base(p)]
    for pname, p in finais:
        if key in pname or pname in key:
            return p
    palavras = [w for w in key.split() if len(w) > 3 and w != 'selectus']
    if palavras:
        for pname, p in finais:
            if all(w in pname for w in palavras):
                return p
    return None


# Nomes do plano de produção que diferem do nome da ficha (id do produto)
REG_ALIASES = {
    'CUSCUZ':                                16,
    'CUSCUZ CARNE SOL':                      16,
    'MIX DE FRUTAS UVA E MANGA':             12,
    'SALADA TERIYAKI COM PROTEINA':           4,
    'SANDUICHE DE PEITO DE PERU':            11,
    'GELATINA DE MORANGO':                   17,
    'GELATINA DE UVA':                       18,
    'OVERNIGHT 180G':                        31,
    'SALADA PEITO DE FRANGO + PROTEINA':     24,
    'MANDIOQUINHA ROSBIFE':                   7,
}


def _calcular_lista(prods, form, estoque_override=None):
    db = get_db()
    ins_map = {}
    for p in prods:
        try:
            qty = float(form.get(f'qty_{p["id"]}', 0) or 0)
        except Exception:
            qty = 0
        if qty <= 0:
            continue
        rend = p['rendimento'] or 1
        _expand_ingredientes(db, p['id'], qty / rend, ins_map)
    db.close()

    lista = []
    _inteiras = {'un','und','unid','pct','pacote','cx','caixa','fardo','saco','bd','bandeja',
                 'dz','duzia','rl','rolo','lt','lata','sc','pt','pote','fatia','balde','galão','galao','garrafa','frasco','maço','maco','mc','bisnaga','bisn'}
    for iid, d in sorted(ins_map.items(), key=lambda x: x[1]['nome']):
        if estoque_override is not None:
            estoque = float(estoque_override.get(iid, 0.0))
        else:
            estoque = (d.get('estoque_atual') or 0.0) + (d.get('estoque_central') or 0.0)
        qtd_nec = max(0.0, d['qtd_uso'] - estoque)
        _qtd = qtd_nec / d['fator_conversao']
        if (d['unidade_compra'] or '').lower() in _inteiras:
            _qtd = math.ceil(_qtd)
        else:
            _qtd = round(_qtd, 2)
        valor_compra = (_qtd * d['preco_compra']) if d['preco_compra'] is not None else None
        sobra = _qtd * d['fator_conversao'] - qtd_nec
        sobra_valor = (sobra / d['fator_conversao'] * d['preco_compra']) if (sobra > 0 and d['preco_compra'] is not None) else None
        lista.append({**d, 'id': iid, 'qtd_necessaria': d['qtd_uso'], 'estoque_disponivel': estoque,
                      'qtd_compra': _qtd, 'valor': valor_compra, 'sobra': sobra, 'sobra_valor': sobra_valor})
    custo_total = sum(i['valor'] for i in lista if i['valor'] is not None)
    return lista, custo_total


@app.route('/producao/exportar', methods=['POST'])
def producao_exportar():
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        flash('openpyxl não instalado. Execute: pip install openpyxl', 'danger')
        return redirect(url_for('producao'))

    db = get_db()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    db.close()
    lista, custo_total = _calcular_lista(prods, request.form)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Lista de Compras'

    # Cores
    verde_escuro = '375623'
    verde_claro  = 'E8F5E9'
    laranja      = 'FFF3E0'
    cinza_header = '1A3A5C'
    branco       = 'FFFFFF'

    def cell_fill(color):
        return PatternFill('solid', fgColor=color)

    def border_thin():
        s = Side(style='thin', color='CCCCCC')
        return Border(left=s, right=s, top=s, bottom=s)

    # Título
    ws.merge_cells('A1:K1')
    ws['A1'] = f'Lista de Compras — Mercado Selectus'
    ws['A1'].font = Font(bold=True, size=14, color=branco)
    ws['A1'].fill = cell_fill(cinza_header)
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 28

    ws.merge_cells('A2:K2')
    ws['A2'] = f'Gerado em {datetime.now().strftime("%d/%m/%Y %H:%M")}'
    ws['A2'].font = Font(italic=True, size=10, color='666666')
    ws['A2'].alignment = Alignment(horizontal='center')
    ws.row_dimensions[2].height = 16

    # Cabeçalho
    headers = ['#', 'Insumo', 'Fornecedor', 'Conteúdo/Emb.', 'Qtd. Necessária', 'Unid. Uso',
               'Em Estoque', 'Qtd. a Comprar', 'Unid. Compra', 'Preço / Unid. (R$)', 'Valor Previsto (R$)']
    for col, h in enumerate(headers, 1):
        c = ws.cell(row=4, column=col, value=h)
        c.font = Font(bold=True, color=branco, size=10)
        c.fill = cell_fill(verde_escuro)
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = border_thin()
    ws.row_dimensions[4].height = 32

    # Dados
    for i, item in enumerate(lista, 1):
        row = i + 4
        fill = cell_fill(verde_claro) if i % 2 == 0 else cell_fill(branco)
        if item['qtd_compra'] == 0:
            fill = cell_fill('F1F8E9')

        vals = [
            i,
            item['nome'],
            item.get('fornecedor') or '—',
            item.get('pkg_info') or '—',
            round(item['qtd_necessaria'], 2),
            item['unidade_uso'],
            round(item['estoque_disponivel'], 2) if item['estoque_disponivel'] else '—',
            item['qtd_compra'] if item['qtd_compra'] > 0 else 'Coberto',
            item['unidade_compra'],
            item['preco_compra'] if item['preco_compra'] else '—',
            round(item['valor'], 2) if item['preco_compra'] and item['qtd_compra'] > 0 else '—',
        ]
        aligns = ['center','left','left','left','right','center','right','right','center','right','right']
        for col, (val, aln) in enumerate(zip(vals, aligns), 1):
            c = ws.cell(row=row, column=col, value=val)
            c.fill = fill
            c.alignment = Alignment(horizontal=aln, vertical='center')
            c.border = border_thin()
            c.font = Font(size=10)
            if col in (5, 7, 8) and isinstance(val, (int, float)):
                c.number_format = '#,##0.00'
            if col in (10, 11) and isinstance(val, float):
                c.number_format = 'R$ #,##0.0000'

    # Rodapé total
    total_row = len(lista) + 5
    ws.merge_cells(f'A{total_row}:J{total_row}')
    ws[f'A{total_row}'] = 'VALOR TOTAL PREVISTO DE COMPRAS'
    ws[f'A{total_row}'].font = Font(bold=True, color=branco, size=11)
    ws[f'A{total_row}'].fill = cell_fill(verde_escuro)
    ws[f'A{total_row}'].alignment = Alignment(horizontal='right', vertical='center')
    ws[f'K{total_row}'] = round(custo_total, 2)
    ws[f'K{total_row}'].font = Font(bold=True, color=branco, size=11)
    ws[f'K{total_row}'].fill = cell_fill(verde_escuro)
    ws[f'K{total_row}'].alignment = Alignment(horizontal='right', vertical='center')
    ws[f'K{total_row}'].number_format = 'R$ #,##0.00'
    ws.row_dimensions[total_row].height = 24

    # Larguras das colunas
    widths = [5, 36, 20, 18, 16, 12, 14, 16, 14, 20, 20]
    for col, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(col)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f'lista_compras_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ── Requisições de Produção ────────────────────────────────────────────────

@app.route('/requisicoes')
def requisicoes_lista():
    db = get_db()
    reqs = db.execute('''
        SELECT r.id, r.data, r.status, r.observacao, r.criado_em, r.fechado_em,
               COUNT(ri.id) as n_itens
        FROM requisicoes r
        LEFT JOIN requisicao_itens ri ON ri.requisicao_id = r.id
        GROUP BY r.id
        ORDER BY r.data DESC, r.id DESC
    ''').fetchall()
    db.close()
    return render_template('requisicoes_lista.html', reqs=reqs)


@app.route('/requisicoes/nova', methods=['GET','POST'])
def requisicao_nova():
    db = get_db()
    if request.method == 'POST':
        data      = request.form.get('data') or date.today().isoformat()
        obs       = request.form.get('observacao', '').strip()
        insumo_ids = request.form.getlist('insumo_id')
        qtds       = request.form.getlist('qtd_enviada')

        itens = []
        for iid, q in zip(insumo_ids, qtds):
            try:
                qtd = float(q.replace(',', '.'))
                if qtd > 0:
                    itens.append((int(iid), qtd))
            except (ValueError, TypeError):
                pass

        if not itens:
            flash('Adicione ao menos um insumo com quantidade válida.', 'warning')
            insumos = db.execute('SELECT id, nome, unidade_uso, unidade_compra, estoque_central, qtd_por_embalagem FROM insumos ORDER BY nome COLLATE NOCASE').fetchall()
            db.close()
            return render_template('requisicao_nova.html', insumos=insumos, today=date.today().isoformat())

        nf_origem_id = request.form.get('nf_origem_id', type=int)
        db.execute('INSERT INTO requisicoes (data, status, observacao, nf_origem_id) VALUES (?,?,?,?)',
                   (data, 'aberto', obs or None, nf_origem_id))
        req_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]

        for iid, qtd in itens:
            db.execute('INSERT INTO requisicao_itens (requisicao_id, insumo_id, qtd_enviada) VALUES (?,?,?)',
                       (req_id, iid, qtd))
            # Central → Cozinha
            db.execute('UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) - ? WHERE id = ?', (qtd, iid))
            db.execute('UPDATE insumos SET estoque_atual   = COALESCE(estoque_atual,0)   + ? WHERE id = ?', (qtd, iid))

        db.commit()
        db.close()
        flash(f'Requisição #{req_id} criada — {len(itens)} insumos enviados para produção.', 'success')
        return redirect(url_for('requisicao_ver', id=req_id))

    insumos = db.execute('SELECT id, nome, unidade_uso, unidade_compra, estoque_central, qtd_por_embalagem FROM insumos ORDER BY nome COLLATE NOCASE').fetchall()

    # Pré-carregar itens de uma NF se ?nf_id= fornecido
    nf_id = request.args.get('nf_id', type=int)
    pre_itens = []
    nf_origem = None
    if nf_id:
        nf_origem = db.execute('SELECT * FROM nf_entradas WHERE id=?', (nf_id,)).fetchone()
        if nf_origem:
            # NF confirmada → só itens marcados; pendente → todos com insumo vinculado
            filtro_conf = "AND ni.confirmado=1" if nf_origem['status'] == 'confirmada' else ""
            rows = db.execute(f'''
                SELECT ni.insumo_id, ni.qtd_nf, ni.unid_nf,
                       i.nome, i.unidade_uso, i.unidade_compra,
                       i.estoque_central, i.qtd_por_embalagem
                FROM nf_itens ni
                JOIN insumos i ON i.id = ni.insumo_id
                WHERE ni.nf_id=? AND ni.insumo_id IS NOT NULL {filtro_conf}
                ORDER BY i.nome COLLATE NOCASE
            ''', (nf_id,)).fetchall()
            pre_itens = [dict(r) for r in rows]

    nfs_disponiveis = db.execute(
        "SELECT id, numero, fornecedor, data_emissao FROM nf_entradas ORDER BY id DESC"
    ).fetchall()

    db.close()
    return render_template('requisicao_nova.html', insumos=insumos, today=date.today().isoformat(),
                           pre_itens=pre_itens, nf_origem=nf_origem, nfs=nfs_disponiveis)


@app.route('/requisicoes/<int:id>')
def requisicao_ver(id):
    db = get_db()
    req = db.execute('SELECT * FROM requisicoes WHERE id=?', (id,)).fetchone()
    if not req:
        flash('Requisição não encontrada.', 'danger')
        db.close()
        return redirect(url_for('requisicoes_lista'))
    itens = db.execute('''
        SELECT ri.id, ri.qtd_enviada, ri.qtd_retornada,
               i.id as insumo_id, i.nome, i.unidade_uso
        FROM requisicao_itens ri
        JOIN insumos i ON i.id = ri.insumo_id
        WHERE ri.requisicao_id = ?
        ORDER BY i.nome COLLATE NOCASE
    ''', (id,)).fetchall()
    db.close()
    return render_template('requisicao_ver.html', req=req, itens=itens)


@app.route('/requisicoes/<int:id>/fechar', methods=['POST'])
def requisicao_fechar(id):
    db = get_db()
    req = db.execute('SELECT * FROM requisicoes WHERE id=?', (id,)).fetchone()
    if not req or req['status'] != 'aberto':
        flash('Requisição não encontrada ou já fechada.', 'warning')
        db.close()
        return redirect(url_for('requisicoes_lista'))

    item_ids  = request.form.getlist('item_id')
    retornados = request.form.getlist('qtd_retornada')

    for iid, ret in zip(item_ids, retornados):
        try:
            qtd_ret = float(ret.replace(',', '.')) if ret.strip() else 0.0
        except ValueError:
            qtd_ret = 0.0
        item = db.execute('SELECT * FROM requisicao_itens WHERE id=?', (int(iid),)).fetchone()
        if not item:
            continue
        qtd_ret = min(qtd_ret, item['qtd_enviada'])
        db.execute('UPDATE requisicao_itens SET qtd_retornada=? WHERE id=?', (qtd_ret, int(iid)))
        if qtd_ret > 0:
            # Retorno: Cozinha → Central
            db.execute('UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                       (qtd_ret, item['insumo_id']))
            db.execute('UPDATE insumos SET estoque_atual   = COALESCE(estoque_atual,0)   - ? WHERE id=?',
                       (qtd_ret, item['insumo_id']))

    db.execute("UPDATE requisicoes SET status='fechado', fechado_em=datetime('now','localtime') WHERE id=?", (id,))
    db.commit()
    db.close()
    flash(f'Requisição #{id} fechada — estoque atualizado com o retorno.', 'success')
    return redirect(url_for('requisicao_ver', id=id))


@app.route('/requisicoes/<int:id>/cancelar', methods=['POST'])
def requisicao_cancelar(id):
    db = get_db()
    req = db.execute('SELECT * FROM requisicoes WHERE id=?', (id,)).fetchone()
    if not req or req['status'] != 'aberto':
        db.close()
        return redirect(url_for('requisicoes_lista'))
    itens = db.execute('SELECT insumo_id, qtd_enviada FROM requisicao_itens WHERE requisicao_id=?', (id,)).fetchall()
    for it in itens:
        # Cancelar: devolve à Central e remove da Cozinha
        db.execute('UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                   (it['qtd_enviada'], it['insumo_id']))
        db.execute('UPDATE insumos SET estoque_atual   = COALESCE(estoque_atual,0)   - ? WHERE id=?',
                   (it['qtd_enviada'], it['insumo_id']))
    db.execute("UPDATE requisicoes SET status='cancelado', fechado_em=datetime('now','localtime') WHERE id=?", (id,))
    db.commit()
    db.close()
    flash(f'Requisição #{id} cancelada — estoque restaurado.', 'warning')
    return redirect(url_for('requisicoes_lista'))


@app.route('/requisicoes/<int:id>/excluir', methods=['POST'])
def requisicao_excluir(id):
    db = get_db()
    req = db.execute('SELECT * FROM requisicoes WHERE id=?', (id,)).fetchone()
    if not req:
        db.close()
        return redirect(url_for('requisicoes_lista'))

    itens = db.execute('SELECT insumo_id, qtd_enviada, qtd_retornada FROM requisicao_itens WHERE requisicao_id=?', (id,)).fetchall()

    if req['status'] == 'aberto':
        # Devolve tudo à Central e remove da Cozinha
        for it in itens:
            db.execute('UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                       (it['qtd_enviada'], it['insumo_id']))
            db.execute('UPDATE insumos SET estoque_atual   = COALESCE(estoque_atual,0)   - ? WHERE id=?',
                       (it['qtd_enviada'], it['insumo_id']))
    elif req['status'] == 'fechado':
        # Retorno já voltou à Central no fechamento; devolve apenas o consumo (que ficou na cozinha)
        for it in itens:
            consumo = it['qtd_enviada'] - (it['qtd_retornada'] or 0)
            if consumo > 0:
                db.execute('UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                           (consumo, it['insumo_id']))
                db.execute('UPDATE insumos SET estoque_atual   = COALESCE(estoque_atual,0)   - ? WHERE id=?',
                           (consumo, it['insumo_id']))
    # cancelado: sem efeito no estoque

    db.execute('DELETE FROM requisicoes WHERE id=?', (id,))
    db.commit()
    db.close()
    flash(f'Requisição #{id} excluída — estoque restaurado.', 'success')
    return redirect(url_for('requisicoes_lista'))


@app.route('/requisicoes/consulta')
def requisicao_consulta():
    return render_template('requisicao_consulta.html')


@app.route('/requisicoes/consulta/buscar')
def requisicao_consulta_buscar():
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])
    db = get_db()
    insumos = db.execute('''
        SELECT id, nome, unidade_uso, unidade_compra, fator_conversao,
               COALESCE(estoque_atual, 0) as estoque_atual,
               COALESCE(estoque_central, 0) as estoque_central
        FROM insumos
        WHERE nome LIKE ?
        ORDER BY nome COLLATE NOCASE
        LIMIT 8
    ''', (f'%{q}%',)).fetchall()

    result = []
    for ins in insumos:
        iid  = ins['id']
        fator = ins['fator_conversao'] or 1
        reqs = db.execute('''
            SELECT ri.id as item_id, r.id as req_id, r.data as req_data, r.observacao as req_obs,
                   ri.qtd_enviada,
                   COALESCE((SELECT SUM(rc.qtd_consumida)
                              FROM requisicao_consumos rc WHERE rc.item_id = ri.id), 0) as total_consumido
            FROM requisicao_itens ri
            JOIN requisicoes r ON r.id = ri.requisicao_id
            WHERE ri.insumo_id = ? AND r.status = 'aberto'
            ORDER BY r.data DESC, r.id DESC
        ''', (iid,)).fetchall()

        reqs_list, req_saldo_total = [], 0.0
        for rq in reqs:
            saldo = max(0.0, rq['qtd_enviada'] - rq['total_consumido'])
            req_saldo_total += saldo
            reqs_list.append({
                'item_id': rq['item_id'], 'req_id': rq['req_id'],
                'req_data': rq['req_data'], 'req_obs': rq['req_obs'],
                'qtd_enviada': rq['qtd_enviada'],
                'total_consumido': rq['total_consumido'], 'saldo': saldo,
            })

        movs = db.execute('''
            SELECT 'transferencia' as tipo, r.data as data,
                   ri.qtd_enviada as qtd, r.id as req_id, ri.id as row_id,
                   NULL as obs, NULL as coz_antes, NULL as coz_depois
            FROM requisicao_itens ri
            JOIN requisicoes r ON r.id = ri.requisicao_id
            WHERE ri.insumo_id = ?
            UNION ALL
            SELECT 'consumo' as tipo, rc.data as data,
                   rc.qtd_consumida as qtd, rc.requisicao_id as req_id, rc.id as row_id,
                   rc.obs as obs, NULL as coz_antes, NULL as coz_depois
            FROM requisicao_consumos rc
            WHERE rc.insumo_id = ?
            UNION ALL
            SELECT 'ajuste' as tipo, al.data as data,
                   NULL as qtd, NULL as req_id, al.id as row_id,
                   al.obs as obs,
                   al.estoque_cozinha_antes as coz_antes,
                   al.estoque_cozinha_depois as coz_depois
            FROM insumo_ajuste_log al
            WHERE al.insumo_id = ?
            ORDER BY data DESC, row_id DESC
            LIMIT 15
        ''', (iid, iid, iid)).fetchall()

        result.append({
            'insumo_id': iid, 'insumo_nome': ins['nome'],
            'unidade_uso': ins['unidade_uso'], 'unidade_compra': ins['unidade_compra'],
            'fator': fator,
            'estoque_atual': ins['estoque_atual'],
            'estoque_central': ins['estoque_central'],
            'est_total': ins['estoque_atual'] + ins['estoque_central'],
            'req_saldo_total': req_saldo_total,
            'requisicoes': reqs_list,
            'movimentacoes': [dict(m) for m in movs],
        })

    db.close()
    return jsonify(result)


@app.route('/requisicoes/<int:id>/consumo', methods=['POST'])
def requisicao_consumo_add(id):
    db = get_db()
    item_id   = int(request.form.get('item_id', 0))
    data      = request.form.get('data') or date.today().isoformat()
    qtd_sobra = float((request.form.get('qtd_sobra', '0') or '0').replace(',', '.'))
    total_cozinha_str = request.form.get('total_cozinha', '').replace(',', '.')
    obs       = request.form.get('obs', '').strip() or None

    item = db.execute('''
        SELECT ri.*, r.status FROM requisicao_itens ri
        JOIN requisicoes r ON r.id = ri.requisicao_id
        WHERE ri.id = ? AND ri.requisicao_id = ?
    ''', (item_id, id)).fetchone()
    if not item or item['status'] != 'aberto':
        db.close(); return ('', 204)

    total_consumido = db.execute(
        'SELECT COALESCE(SUM(qtd_consumida),0) FROM requisicao_consumos WHERE item_id=?',
        (item_id,)).fetchone()[0]
    saldo        = max(0.0, item['qtd_enviada'] - total_consumido)
    qtd_sobra    = max(0.0, min(saldo, qtd_sobra))
    qtd_consumida = max(0.0, saldo - qtd_sobra)

    db.execute('''INSERT INTO requisicao_consumos
        (requisicao_id, item_id, insumo_id, data, qtd_consumida, qtd_sobra, obs)
        VALUES (?,?,?,?,?,?,?)''',
        (id, item_id, item['insumo_id'], data, qtd_consumida, qtd_sobra, obs))

    try:
        total_cozinha = float(total_cozinha_str)
        db.execute('UPDATE insumos SET estoque_atual = MAX(0, ?) WHERE id=?',
                   (total_cozinha, item['insumo_id']))
    except (ValueError, TypeError):
        if qtd_consumida > 0:
            db.execute('UPDATE insumos SET estoque_atual = MAX(0, COALESCE(estoque_atual,0) - ?) WHERE id=?',
                       (qtd_consumida, item['insumo_id']))

    db.commit(); db.close()
    return ('', 204)


@app.route('/requisicoes/consumo/<int:cid>/excluir', methods=['POST'])
def requisicao_consumo_excluir(cid):
    db = get_db()
    rc = db.execute('SELECT * FROM requisicao_consumos WHERE id=?', (cid,)).fetchone()
    if not rc:
        db.close(); return ('', 404)
    if rc['qtd_consumida'] and rc['qtd_consumida'] > 0:
        db.execute('UPDATE insumos SET estoque_atual = COALESCE(estoque_atual,0) + ? WHERE id=?',
                   (rc['qtd_consumida'], rc['insumo_id']))
    db.execute('DELETE FROM requisicao_consumos WHERE id=?', (cid,))
    db.commit(); db.close()
    return ('', 204)


@app.route('/insumos/<int:id>/ajustar_estoque', methods=['POST'])
def insumo_ajustar_estoque(id):
    coz = request.form.get('estoque_atual', '').replace(',', '.')
    cen = request.form.get('estoque_central', '').replace(',', '.')
    try:
        coz = float(coz); cen = float(cen)
    except ValueError:
        return jsonify({'ok': False, 'erro': 'Valor inválido'}), 400
    db  = get_db()
    antes = db.execute('SELECT estoque_atual, estoque_central FROM insumos WHERE id=?', (id,)).fetchone()
    db.execute('UPDATE insumos SET estoque_atual=?, estoque_central=? WHERE id=?', (coz, cen, id))
    db.execute('''INSERT INTO insumo_ajuste_log
        (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
         estoque_cozinha_depois, estoque_central_depois)
        VALUES (?, date("now","localtime"), ?, ?, ?, ?)''',
        (id,
         antes['estoque_atual']   if antes else None,
         antes['estoque_central'] if antes else None,
         coz, cen))
    db.commit(); db.close()
    return jsonify({'ok': True, 'estoque_atual': coz, 'estoque_central': cen})


@app.route('/insumo_ajuste_log/<int:lid>/desfazer', methods=['POST'])
def insumo_ajuste_desfazer(lid):
    db  = get_db()
    row = db.execute('SELECT * FROM insumo_ajuste_log WHERE id=?', (lid,)).fetchone()
    if not row:
        db.close(); return jsonify({'ok': False, 'erro': 'Registro não encontrado'}), 404
    db.execute('UPDATE insumos SET estoque_atual=?, estoque_central=? WHERE id=?',
               (row['estoque_cozinha_antes'], row['estoque_central_antes'], row['insumo_id']))
    db.execute('DELETE FROM insumo_ajuste_log WHERE id=?', (lid,))
    db.commit(); db.close()
    return jsonify({'ok': True})


# ─── Entrada de Nota Fiscal ──────────────────────────────────────────────────

@app.route('/nf')
def nf_lista():
    db  = get_db()
    nfs = db.execute('''
        SELECT e.*,
               COUNT(i.id)                          AS total_itens,
               SUM(CASE WHEN i.confirmado=1 THEN 1 ELSE 0 END) AS itens_confirmados
        FROM nf_entradas e
        LEFT JOIN nf_itens i ON i.nf_id = e.id
        GROUP BY e.id
        ORDER BY e.id DESC
    ''').fetchall()
    db.close()
    return render_template('nf_lista.html', nfs=nfs)


@app.route('/nf/manual', methods=['GET', 'POST'])
def nf_manual():
    import json as _json
    from datetime import date as _date
    db = get_db()
    insumos = db.execute('SELECT id, nome, unidade_compra FROM insumos ORDER BY nome COLLATE NOCASE').fetchall()
    fornecedores = db.execute('SELECT nome FROM ep_fornecedores WHERE ativo=1 ORDER BY nome COLLATE NOCASE').fetchall()

    if request.method == 'POST':
        fornecedor  = request.form.get('fornecedor', '').strip()
        data_emis   = request.form.get('data_emissao', '')
        numero_nf   = request.form.get('numero_nf', '').strip() or 'MANUAL'
        serie       = request.form.get('serie', '').strip() or '1'

        # coleta itens do formulário (índices 0..N)
        itens = []
        for key in request.form:
            if key.startswith('insumo_id_'):
                i = key.split('_')[-1]
                ins_id = request.form.get(f'insumo_id_{i}', '').strip()
                qtd_s  = request.form.get(f'qtd_{i}', '').replace(',', '.').strip()
                preco_s = request.form.get(f'preco_{i}', '').replace(',', '.').strip()
                if ins_id and qtd_s:
                    try:
                        qtd   = float(qtd_s)
                        preco = float(preco_s) if preco_s else None
                        itens.append((int(ins_id), qtd, preco))
                    except ValueError:
                        pass

        if not fornecedor or not itens:
            flash('Informe o fornecedor e ao menos um item.', 'danger')
            db.close()
            return render_template('nf_manual.html', insumos=insumos, fornecedores=fornecedores,
                                   hoje=str(_date.today()),
                                   insumos_json=_json.dumps([{'id': r['id'], 'nome': r['nome'], 'unidade': r['unidade_compra'] or ''} for r in insumos]))

        total = sum(qtd * (preco or 0) for _, qtd, preco in itens)
        db.execute(
            "INSERT INTO nf_entradas (numero, serie, fornecedor, data_emissao, total, status) VALUES (?,?,?,?,?,'confirmada')",
            (numero_nf, serie, fornecedor, data_emis, total)
        )
        nf_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]

        for ins_id, qtd, preco in itens:
            db.execute(
                'INSERT INTO nf_itens (nf_id, descricao_nf, qtd_nf, unid_nf, vlr_unit, insumo_id, qtd_entrada, confirmado) VALUES (?,?,?,?,?,?,?,1)',
                (nf_id, '', qtd, '', preco, ins_id, qtd)
            )
            db.execute(
                'UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                (qtd, ins_id)
            )
            if preco and preco > 0:
                db.execute('UPDATE insumos SET preco_compra=?, data_revisao_custo=? WHERE id=?',
                           (preco, data_emis, ins_id))
                db.execute(
                    'INSERT INTO insumo_preco_historico (insumo_id, preco, data_ref, nf_id, fornecedor) VALUES (?,?,?,?,?)',
                    (ins_id, preco, data_emis, nf_id, fornecedor)
                )

        db.commit()
        db.close()
        flash(f'NF manual lançada — {len(itens)} insumo(s) adicionado(s) ao estoque central.', 'success')
        return redirect(url_for('nf_lista'))

    db.close()
    insumos_json = _json.dumps([{'id': r['id'], 'nome': r['nome'], 'unidade': r['unidade_compra'] or ''} for r in insumos])
    return render_template('nf_manual.html', insumos=insumos, fornecedores=fornecedores,
                           hoje=str(_date.today()), insumos_json=insumos_json)


# ── helpers NF import ─────────────────────────────────────────────────────────

def _nf_norm(s):
    import unicodedata, re as _re
    s = unicodedata.normalize('NFD', s or '').encode('ascii', 'ignore').decode().lower()
    return _re.sub(r'\s+', ' ', s).strip()


def _parse_danfe(pdf_bytes):
    import pdfplumber, re, io

    text = ''
    tables = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text += (page.extract_text() or '') + '\n'
            tbls = page.extract_tables()
            if tbls:
                tables.extend(tbls)

    # ── Header ──
    m = re.search(r'N[°º\.]\s*([\d\.]+)', text)
    numero = re.sub(r'[^\d]', '', m.group(1)) if m else '0'

    m = re.search(r'[Ss][eé]rie\s*[:\-]?\s*0*(\d+)', text)
    serie = m.group(1) if m else '1'

    fornecedor = ''
    m = re.search(r'([A-ZÁÀÃÂÉÊÍÓÔÕÚÜÇ][A-ZÁÀÃÂÉÊÍÓÔÕÚÜÇ\s&\.\/\-]{5,60}(?:LTDA|S\.?A\.?|EIRELI|ME|EPP|DO BRASIL)\.?)', text)
    if m:
        fornecedor = re.sub(r'\s+', ' ', m.group(1)).strip()

    data_emissao = ''
    for pat in [r'[Ee]miss[ãa]o\s*[:\-]?\s*(\d{2}/\d{2}/\d{4})',
                r'(\d{2}/\d{2}/20\d{2})']:
        m = re.search(pat, text)
        if m:
            data_emissao = m.group(1)
            break

    total = 0.0
    for pat in [r'[Vv]alor\s+[Tt]otal\s+da\s+[Nn]ota\s*[R$\s]*([\d\.]+,\d+)',
                r'TOTAL\s+DA\s+NOTA\s*[R$\s]*([\d\.]+,\d+)',
                r'[Tt]otal\s+[R$\s]*([\d\.]+,\d+)']:
        m = re.search(pat, text)
        if m:
            try:
                total = float(m.group(1).replace('.', '').replace(',', '.'))
            except Exception:
                pass
            break

    header = {'numero': numero, 'serie': serie, 'fornecedor': fornecedor,
               'data_emissao': data_emissao, 'total': total}

    # ── Products ──
    def _br_float(s):
        try:
            return float(str(s or '').strip().replace('.', '').replace(',', '.'))
        except Exception:
            return None

    def _clean_unit(s):
        # Remove conteúdo após \n (e.g. 'UND\n9' → 'UND') e dígitos finais ('KG9' → 'KG')
        s = str(s or '').split('\n')[0].strip().upper()
        s = re.sub(r'\d+$', '', s).strip()
        return s or 'UND'

    items = []

    # ── Método 1: tabela estruturada padrão DANFE (13 colunas) ──
    # Colunas fixas: [CodProd, Desc, CodBarras, NCM, CST, CFOP, UNID, QUANT, VlrUnit, VlrTotal, ...]
    _cod_prod_re = re.compile(r'^[A-Z]{1,3}\d{3,}', re.IGNORECASE)

    def _is_danfe_table(table):
        """Retorna True se a tabela parece ser a tabela de itens do DANFE."""
        if not table or len(table) < 1:
            return False
        row0 = [str(c or '') for c in table[0]]
        if len(row0) != 13:
            return False
        # Caso 1: linha de cabeçalho com 'DESCRI' ou 'PRODUTO' (página 1)
        header_txt = ' '.join(row0).upper()
        if 'DESCRI' in header_txt or 'PRODUTO' in header_txt:
            return True
        # Caso 2: linha de dados sem cabeçalho (páginas 2+) — col[0] é código de produto
        if _cod_prod_re.match(row0[0].split('\n')[0]):
            return True
        return False

    def _is_header_row(row):
        """True se a linha é o cabeçalho (não contém quantidade numérica na col 7)."""
        cells = [str(c or '').strip() for c in row]
        return len(cells) >= 8 and _br_float(cells[7]) is None

    for table in tables:
        if not _is_danfe_table(table):
            continue
        for row in table:
            if not row or len(row) < 10:
                continue
            if _is_header_row(row):
                continue
            cells = [str(c or '').strip() for c in row]
            desc = cells[1].split('\n')[0].strip()
            if not desc or len(desc) < 3:
                continue
            unid     = _clean_unit(cells[6])
            qtd      = _br_float(cells[7])
            vlr_unit = _br_float(cells[8])
            total    = _br_float(cells[9])
            if not qtd or qtd <= 0:
                continue
            items.append({
                'descricao': desc,
                'qtd': qtd,
                'unid': unid,
                'vlr_unit': vlr_unit or 0.0,
                'total': total or 0.0,
            })

    # ── Método 2: fallback por regex no texto bruto ──
    if not items:
        UNITS = {'UND','UN','KG','KGS','LT','LTA','PCT','MCO','CX','CXA','BDJ',
                 'SC','FD','G','ML','L','BISNAGA','MACO','BALDE','FRD'}
        pat = re.compile(
            r'^[\s\d]{0,6}([A-Z][A-Z0-9/\.\s\-]{4,50}?)\s+'
            r'(\d+[,\.]\d+)\s+'
            r'(' + '|'.join(UNITS) + r')\s+'
            r'(\d+[,\.]\d+)',
            re.MULTILINE | re.IGNORECASE
        )
        for m in pat.finditer(text):
            try:
                desc = m.group(1).strip()
                if len(desc) < 4 or desc.upper() in UNITS:
                    continue
                qtd = float(m.group(2).replace(',', '.'))
                unid = m.group(3).upper()
                vlr = float(m.group(4).replace(',', '.'))
                items.append({'descricao': desc, 'qtd': qtd, 'unid': unid,
                              'vlr_unit': vlr, 'total': round(qtd * vlr, 2)})
            except Exception:
                continue

    # Consolidate duplicates
    from collections import OrderedDict
    seen = OrderedDict()
    for it in items:
        key = it['descricao'].upper()
        if key in seen:
            seen[key]['qtd'] = round(seen[key]['qtd'] + it['qtd'], 4)
            seen[key]['total'] = round(seen[key]['total'] + it['total'], 2)
        else:
            seen[key] = dict(it)

    return header, list(seen.values())


def _match_insumo_nf(descricao_nf, insumos):
    """Returns (insumo_id, obs). Uses fuzzy matching."""
    import difflib
    nd = _nf_norm(descricao_nf)
    best_ratio = 0.0
    best_id = None
    best_nome = ''
    for ins in insumos:
        ni = _nf_norm(ins['nome'])
        # exact substring
        if ni in nd or nd in ni:
            return ins['id'], 'Checar: match por substring'
        r = difflib.SequenceMatcher(None, nd, ni).ratio()
        if r > best_ratio:
            best_ratio = r
            best_id = ins['id']
            best_nome = ins['nome']
    if best_ratio >= 0.55:
        return best_id, f'Checar: similaridade {best_ratio:.0%} com "{best_nome}"'
    return None, 'Sem match — vincular manualmente'


@app.route('/nf/debug-pdf', methods=['POST'])
def nf_debug_pdf():
    """Diagnóstico: mostra texto e tabelas extraídos do PDF."""
    import pdfplumber, io, json
    arq = request.files.get('pdf')
    if not arq:
        return jsonify({'erro': 'sem arquivo'})
    pdf_bytes = arq.read()
    result = {'pages': []}
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for i, page in enumerate(pdf.pages):
            txt = page.extract_text() or ''
            tbls = page.extract_tables() or []
            result['pages'].append({
                'page': i+1,
                'text_lines': txt.split('\n')[:80],
                'tables': tbls[:5]
            })
    return jsonify(result)


@app.route('/nf/importar', methods=['POST'])
def nf_importar():
    arq = request.files.get('pdf')
    if not arq or not arq.filename.lower().endswith('.pdf'):
        flash('Selecione um arquivo PDF de nota fiscal.', 'danger')
        return redirect(url_for('nf_lista'))

    pdf_bytes = arq.read()
    try:
        header, itens = _parse_danfe(pdf_bytes)
    except Exception as e:
        flash(f'Erro ao processar PDF: {e}', 'danger')
        return redirect(url_for('nf_lista'))

    if not itens:
        flash('Nenhum item de produto encontrado no PDF. Verifique se é um DANFE válido.', 'warning')
        return redirect(url_for('nf_lista'))

    db = get_db()

    # Duplicate check
    existing = db.execute(
        'SELECT id FROM nf_entradas WHERE numero=? AND serie=?',
        (header['numero'], header['serie'])
    ).fetchone()
    if existing:
        db.close()
        flash(f'NF {header["numero"]} série {header["serie"]} já está importada.', 'warning')
        return redirect(url_for('nf_confirmar', nf_id=existing['id']))

    db.execute(
        '''INSERT INTO nf_entradas (numero, serie, fornecedor, data_emissao, total, status)
           VALUES (?, ?, ?, ?, ?, 'pendente')''',
        (header['numero'], header['serie'], header['fornecedor'],
         header['data_emissao'], header['total'])
    )
    nf_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]

    insumos = db.execute('SELECT id, nome FROM insumos').fetchall()
    for it in itens:
        ins_id, obs = _match_insumo_nf(it['descricao'], insumos)
        db.execute(
            '''INSERT INTO nf_itens
               (nf_id, descricao_nf, qtd_nf, unid_nf, vlr_unit, total_item,
                insumo_id, qtd_entrada, obs)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (nf_id, it['descricao'], it['qtd'], it['unid'],
             it['vlr_unit'], it['total'], ins_id, it['qtd'], obs)
        )

    db.commit()
    db.close()
    flash(f'NF {header["numero"]} importada com {len(itens)} itens.', 'success')
    return redirect(url_for('nf_confirmar', nf_id=nf_id))


@app.route('/insumos/<int:insumo_id>/historico_preco')
def insumo_historico_preco(insumo_id):
    db = get_db()
    insumo = db.execute('SELECT * FROM insumos WHERE id=?', (insumo_id,)).fetchone()
    if not insumo:
        db.close()
        return 'Insumo não encontrado', 404
    historico = db.execute('''
        SELECT h.*, n.numero AS nf_numero
        FROM insumo_preco_historico h
        LEFT JOIN nf_entradas n ON n.id = h.nf_id
        WHERE h.insumo_id = ?
        ORDER BY h.data_ref DESC, h.id DESC
    ''', (insumo_id,)).fetchall()
    db.close()
    return render_template('insumo_historico_preco.html', insumo=insumo, historico=historico)


@app.route('/nf/<int:nf_id>/excluir', methods=['POST'])
def nf_excluir(nf_id):
    db = get_db()
    db.execute('DELETE FROM nf_itens WHERE nf_id=?', (nf_id,))
    db.execute('DELETE FROM nf_entradas WHERE id=?', (nf_id,))
    db.commit(); db.close()
    flash('NF excluída.', 'warning')
    return redirect(url_for('nf_lista'))


@app.route('/nf/<int:nf_id>/confirmar', methods=['GET', 'POST'])
def nf_confirmar(nf_id):
    db  = get_db()
    nf  = db.execute('SELECT * FROM nf_entradas WHERE id=?', (nf_id,)).fetchone()
    if not nf:
        db.close()
        return 'NF não encontrada', 404

    if request.method == 'POST':
        itens = db.execute(
            'SELECT * FROM nf_itens WHERE nf_id=?', (nf_id,)
        ).fetchall()
        for item in itens:
            iid    = str(item['id'])
            incl   = request.form.get(f'incl_{iid}')
            ins_id = request.form.get(f'ins_{iid}', '').strip()
            qtd    = request.form.get(f'qtd_{iid}', '').replace(',', '.').strip()
            obs    = request.form.get(f'obs_{iid}', '').strip()
            try:
                qtd_f = float(qtd) if qtd else 0.0
            except ValueError:
                qtd_f = 0.0
            ins_id_v = int(ins_id) if ins_id and ins_id.isdigit() else None
            db.execute('''UPDATE nf_itens SET insumo_id=?, qtd_entrada=?, obs=?, confirmado=?
                          WHERE id=?''',
                       (ins_id_v, qtd_f, obs, 1 if incl else 0, int(iid)))
            if incl and ins_id_v and qtd_f > 0:
                db.execute(
                    'UPDATE insumos SET estoque_central = COALESCE(estoque_central,0) + ? WHERE id=?',
                    (qtd_f, ins_id_v)
                )
                # Atualiza custo unitário do insumo com o valor da NF
                if item['vlr_unit'] and item['vlr_unit'] > 0:
                    db.execute(
                        'UPDATE insumos SET preco_compra=?, data_revisao_custo=? WHERE id=?',
                        (item['vlr_unit'], nf['data_emissao'], ins_id_v)
                    )
                    # Registra no histórico de preços
                    db.execute(
                        '''INSERT INTO insumo_preco_historico (insumo_id, preco, data_ref, nf_id, fornecedor)
                           VALUES (?, ?, ?, ?, ?)''',
                        (ins_id_v, item['vlr_unit'], nf['data_emissao'], nf_id, nf['fornecedor'])
                    )
        db.execute("UPDATE nf_entradas SET status='confirmada' WHERE id=?", (nf_id,))
        db.commit()
        db.close()
        flash('Entrada confirmada e estoque atualizado.', 'success')
        return redirect(url_for('nf_lista'))

    itens   = db.execute(
        '''SELECT ni.*, ins.nome AS ins_nome, ins.unidade_compra,
                  ins.estoque_central, ins.estoque_atual,
                  ins.qtd_por_embalagem, ins.unid_embalagem
           FROM nf_itens ni
           LEFT JOIN insumos ins ON ins.id = ni.insumo_id
           WHERE ni.nf_id=? ORDER BY ni.id''', (nf_id,)
    ).fetchall()
    insumos = db.execute(
        'SELECT id, nome, unidade_compra FROM insumos ORDER BY nome'
    ).fetchall()
    # Requisições geradas a partir desta NF + itens que ficaram de fora
    requisicoes_nf = db.execute(
        'SELECT * FROM requisicoes WHERE nf_origem_id=? ORDER BY id DESC', (nf_id,)
    ).fetchall()
    itens_fora = []
    for req in requisicoes_nf:
        fora = db.execute('''
            SELECT ni.descricao_nf, ni.qtd_nf, ni.unid_nf, i.nome AS insumo_nome,
                   ni.insumo_id, ? AS req_id, ? AS req_data
            FROM nf_itens ni
            LEFT JOIN insumos i ON i.id = ni.insumo_id
            WHERE ni.nf_id = ?
              AND ni.insumo_id IS NOT NULL
              AND ni.insumo_id NOT IN (
                  SELECT insumo_id FROM requisicao_itens WHERE requisicao_id = ?
              )
        ''', (req['id'], req['data'], nf_id, req['id'])).fetchall()
        itens_fora.extend([dict(r) for r in fora])
    db.close()
    return render_template('nf_confirmar.html', nf=nf, itens=itens, insumos=insumos,
                           requisicoes_nf=requisicoes_nf, itens_fora=itens_fora)


@app.route('/estoque-revenda')
def estoque_revenda():
    return redirect(url_for('estoque_pdv', pdv='central'))


def _ler_preco(texto):
    texto = (texto or '').replace('R$', '').strip()
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    try:
        valor = float(texto)
    except ValueError:
        return None
    return round(valor, 2) if valor > 0 else None


def _salvar_preco_revenda(db, produto_id, preco, fornecedor):
    """Grava preço e fornecedor de um produto de revenda; mudança de preço entra no histórico."""
    atual = db.execute('SELECT preco, fornecedor FROM estoque_revenda WHERE id=?', (produto_id,)).fetchone()
    if not atual:
        return
    fornecedor = (fornecedor or '').strip() or None
    if preco is None:
        preco = atual['preco']
    elif atual['preco'] is None or abs(atual['preco'] - preco) >= 0.005:
        db.execute('''INSERT INTO historico_precos_revenda (produto_id, preco_anterior, preco_novo, fornecedor)
                      VALUES (?,?,?,?)''', (produto_id, atual['preco'], preco, fornecedor))
    db.execute('UPDATE estoque_revenda SET preco=?, fornecedor=? WHERE id=?', (preco, fornecedor, produto_id))


@app.route('/estoque-revenda/<int:id>/historico')
def estoque_revenda_historico(id):
    db = get_db()
    item = db.execute('SELECT nome FROM estoque_revenda WHERE id=?', (id,)).fetchone()
    hist = db.execute('''SELECT preco_anterior, preco_novo, fornecedor,
                                datetime(data_registro, '-3 hours') AS data
                         FROM historico_precos_revenda WHERE produto_id=? ORDER BY id DESC''', (id,)).fetchall()
    db.close()
    return jsonify(nome=item['nome'] if item else '', historico=[dict(r) for r in hist])


_PDV_LABELS = {'central': 'Central', 'amaro': 'Amaro', 'portugues': 'Portugues', 'izabel': 'Izabel'}
_PDV_COLORS = {'central': '1a3a5c', 'amaro': '1a5c2e', 'portugues': '7d3c0e', 'izabel': '5b1a6e'}


@app.route('/estoque-pdv/<pdv>', methods=['GET', 'POST'])
def estoque_pdv(pdv):
    pdv = pdv.lower()
    pdv_label = _PDV_LABELS.get(pdv)
    if not pdv_label:
        return redirect(url_for('estoque_pdv', pdv='central'))
    pdv_color = _PDV_COLORS.get(pdv, '1a3a5c')
    db = get_db()
    db.execute('''CREATE TABLE IF NOT EXISTS estoque_revenda (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        categoria TEXT NOT NULL,
        subcategoria TEXT,
        nome TEXT NOT NULL,
        unidade TEXT DEFAULT 'un',
        estoque_atual REAL DEFAULT 0,
        estoque_minimo REAL DEFAULT 0,
        ativo INTEGER NOT NULL DEFAULT 1
    )''')
    db.commit()
    try:
        db.execute('ALTER TABLE estoque_revenda ADD COLUMN subcategoria TEXT')
        db.commit()
    except Exception:
        pass
    try:
        db.execute("ALTER TABLE estoque_revenda ADD COLUMN pdv TEXT DEFAULT 'Central'")
        db.execute("UPDATE estoque_revenda SET pdv = 'Central' WHERE pdv IS NULL OR pdv = ''")
        db.commit()
    except Exception:
        pass
    # propagar novos produtos do Central para este PDV
    if pdv != 'central':
        central_nomes = {r[0] for r in db.execute("SELECT nome FROM estoque_revenda WHERE pdv='Central' AND ativo=1").fetchall()}
        pdv_nomes    = {r[0] for r in db.execute("SELECT nome FROM estoque_revenda WHERE pdv=?", (pdv_label,)).fetchall()}
        for nome_c in central_nomes - pdv_nomes:
            p = db.execute("SELECT categoria, unidade FROM estoque_revenda WHERE pdv='Central' AND nome=? LIMIT 1", (nome_c,)).fetchone()
            if p:
                db.execute("INSERT INTO estoque_revenda (categoria, nome, unidade, estoque_atual, estoque_minimo, pdv) VALUES (?,?,?,0,0,?)",
                           (p[0], nome_c, p[1] or 'un', pdv_label))
        db.commit()

    # seed Central if empty
    if pdv == 'central' and not db.execute("SELECT 1 FROM estoque_revenda WHERE pdv='Central' LIMIT 1").fetchone():
        _seed = [
            ('Açaí', 'AÇAI NATURAL'),
            ('Açaí', 'AÇAI COM LEITINHO'),
            ('Açaí', 'AÇAI COM GREGO'),
            ('Açaí', 'AÇAI COM MARACUJÁ'),
            ('Açaí', 'AÇAÍ COM CUPUAÇU'),
            ('Açaí', 'AÇAI COM BANANA'),
            ('Açaí', 'AÇAI COM MORANGO'),
            ('Barra de cereais', 'BARRA DE FRUTA NUTRY DE COCO'),
            ('Barra de cereais', 'BARRA DE FRUTA NUTRY DE BANANA COM CHOCOLATE'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY BANANA E MEL'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY AVELA'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY BOLO DE CHOCOLATE'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY MORANGO COM CHOCOLATE'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY COCO COM CHOCOLATE'),
            ('Barra de cereais', 'BARRA DE CEREAL NUTRY CAPPUCCINO'),
            ('Barras Proteícas', 'PROTEIN CHOCOLATE 30G'),
            ('Barras Proteícas', 'PROTEIN COOKIES 30G'),
            ('Barras Proteícas', 'BARRA SUPINO PROTEIN CAPPUCCINO 30G'),
            ('Barras Proteícas', 'BARRA SUPINO PROTEIN CHOCOCOLATE 30G'),
            ('Barras Proteícas', 'BARRA SUPINO PROTEIN COCO 30G'),
            ('Bebidas proteícas', 'WHEYFIT ZERO CHOCOLATE 250ML'),
            ('Bebidas proteícas', 'NESCAFE PRO ENERGY'),
            ('Bebidas proteícas', 'WHEYFIT ZERO CAPPUCCINO 250ML'),
            ('Bebidas proteícas', 'WHEYFIT ZERO ABACATE 250ML'),
            ('Bebidas proteícas', 'WHEYFIT ZERO COCO COM BATATA 250ML'),
            ('Bebidas proteícas', 'WHEYFIT ZERO BAUNILHA 250ML'),
            ('Bebidas proteícas', 'YOPRO MORANGO 250ML'),
            ('Bebidas proteícas', 'YOPRO CHOCOLATE 250ML'),
            ('Bebidas proteícas', 'WHEYFIT ZERO MILHO VERDE 250ML'),
            ('Bebidas proteícas', 'PARMALAT MORANGO FIT 250ML'),
            ('Bebidas proteícas', 'PARMALAT CHOCOLATE FIT 23 GR 250ML'),
            ('Bebidas proteícas', 'WHEYFIT ZERO PISTACHE 250ML'),
            ('Bebidas proteícas', 'PARMALAT FIT MORANGO 100G'),
            ('Bebidas proteícas', 'YOPRO COC/BAT DOCE EDGE 250ML'),
            ('Bebidas proteícas', 'YOPRO CAPUCCINO 250ML'),
            ('Brownies', 'BROWNIE DOCE DE LEITE'),
            ('Brownies', 'BROWNIE NINHO'),
            ('Brownies', 'BROWNIE GANACHE'),
            ('Brownies', 'BROWNIE CHOCOLATE'),
            ('Brownies', 'BROWNIE - 80g'),
            ('Chás', 'CHA PRETO PESSEGO GOOD LIFE GARRAFA 270ML'),
            ('Chás', 'CHA PRETO LIMAO GOOD LIFE GARRAFA 270ML'),
            ('Chás', 'ICE TEA LEAO PESSEGO - 300ML'),
            ('Chás', 'ICE TEA LEAO LIMAO - 300ML'),
            ('Chás', 'CHA ICE TEA LEAO LIMAO ZERO 300 ML - 300ML'),
            ('Chás', 'CHA ICE TEA LEAO PESSEGO 250 ML - 250ML'),
            ('Chás', 'CHA ICE TEA LEAO PESSEGO ZERO 250 ML - 250ML'),
            ('Cuscuz', 'CUSCUZ'),
            ('Energéticos', 'GUARA MIX 290ML'),
            ('Energéticos', 'REDBULL'),
            ('Energéticos', 'ENERGETICO BALY CEREJA SEM AÇUCAR'),
            ('Energéticos', 'REDBULL ZERO'),
            ('Energéticos', 'BALY AMORA COM HORTELA SEM AÇUCAR 250ML'),
            ('Energéticos', 'BALY MELANCIA 250ML'),
            ('Energéticos', 'BALY MAÇA VERDE 250ML'),
            ('Energéticos', 'REDBULL MELANCIA'),
            ('Energéticos', 'BALY MAÇA VERDE SEM AÇUCAR 473ML'),
            ('Energéticos', 'BALY TRADICIONAL 250ML'),
            ('Energéticos', 'BALY TROPICAL 250ML'),
            ('Energéticos', 'BALY COCO E AÇAI 250ML'),
            ('Energéticos', 'BALY UVA VERDE 250ML'),
            ('Energéticos', 'REDBULL 355ML'),
            ('Energéticos', 'BALY MELANCIA ZERO 473ML'),
            ('Energéticos', 'BALY FLY NOW 250ML'),
            ('Energéticos', 'BALY MACA VERDE 250ML'),
            ('Frutas', 'MANGA EM PEDAÇOS'),
            ('Frutas', 'MIX DE FRUTAS UVA E MANGA'),
            ('Frutas', 'TANGERINA DESCASCADA'),
            ('Frutas', 'SALADA DE FRUTAS'),
            ('Frutas', 'MIX DE FRUTAS UVA E MELAO - 150G'),
            ('Frutas', 'SALADA DE FRUTAS - 180G'),
            ('Guloseimas', 'SONHO DE VALSA - 20g'),
            ('Guloseimas', 'OURO BRANCO - 20g'),
            ('Guloseimas', 'PAÇOQUITA'),
            ('Guloseimas', 'CHOKITO - 32G'),
            ('Guloseimas', 'CHOCOLATE TALENTO MEIO AMARGO AMENDOAS - 25G'),
            ('Guloseimas', 'CHOCOLATE CHARGE 40G'),
            ('Guloseimas', 'BIS XTRA ORIGINAL - 45g'),
            ('Guloseimas', 'CHOCOLATE TALENTO AVELAS 25g - 25G'),
            ('Guloseimas', 'JUJUBA'),
            ('Guloseimas', 'TALENTO CEREAIS E PASSAS - 25G'),
            ('Guloseimas', 'BATON - 16g'),
            ('Guloseimas', 'CHOCOLATE TALENTO AMENDOAS E PASSAS - 25G'),
            ('Guloseimas', 'PRESTIGIO'),
            ('Guloseimas', 'MINI OREO'),
            ('Guloseimas', 'KITKAT WHITE'),
            ('Guloseimas', 'CHOCOLATE LOLLO 28G'),
            ('Guloseimas', 'CHOCOLATE TALENTO CASTANHA DO PARA - 25G'),
            ('Guloseimas', 'CHOCOLATE TALENTO AVELAS DIET 25g'),
            ('Guloseimas', 'KITKAT'),
            ('Guloseimas', 'KITKAT DARK'),
            ('Guloseimas', 'MMS AMENDOIM 40G'),
            ('Guloseimas', 'PRESTIGIO DARK'),
            ('Guloseimas', 'PE DE MOÇA'),
            ('Guloseimas', 'BEIJO DE LEITE'),
            ('Guloseimas', 'BRIGADEIRO DOCES VIEIRA'),
            ('Guloseimas', 'COCADA BAIANA DOCES VIEIRA'),
            ('Guloseimas', 'BATON EXTRA MILK'),
            ('Guloseimas', 'MMS CHOCOLATE 40G'),
            ('Guloseimas', 'PAÇOQUITA DIET'),
            ('Guloseimas', 'TRENTO CHOCOLATE'),
            ('Guloseimas', 'PRESTIGIO BRANCO'),
            ('Guloseimas', 'CHOCOLATE BRANCO LAKA 28G'),
            ('Guloseimas', 'TRIDENT HORTELA 8G'),
            ('Guloseimas', 'JUJUBA IOGURTE'),
            ('Guloseimas', 'PIPOCA DOCE OK CHIPS'),
            ('Guloseimas', 'TRIDENT MENTA 8G'),
            ('Guloseimas', 'TRENTO MASSIMO CHOCOLATE'),
            ('Guloseimas', 'NUTELLA B READY'),
            ('Guloseimas', 'CHOCOLATE LACTA AO LEITE 28G'),
            ('Guloseimas', 'HALLS EXTRA FORTE'),
            ('Guloseimas', 'BISCOITO OREO - 36G'),
            ('Guloseimas', 'HALLS CEREJA'),
            ('Guloseimas', 'TRENTO AVELÃ'),
            ('Guloseimas', 'BATON DUO'),
            ('Guloseimas', 'TRENTO DUO'),
            ('Guloseimas', 'DIAMANTE NEGRO 28G'),
            ('Guloseimas', 'ESCURETO 35,6G'),
            ('Guloseimas', 'SNICKERS'),
            ('Guloseimas', 'TORCIDA PIMENTA MEXICANA - 35G'),
            ('Guloseimas', 'BATON CREME'),
            ('Guloseimas', 'AMENDOIM HELENA MENDORATO'),
            ('Guloseimas', 'FINI BEIJOS 15G'),
            ('Guloseimas', 'SNICKERS BRANCO'),
            ('Guloseimas', 'TORCIDA QUEIJO - 35G'),
            ('Guloseimas', 'FINI BANANAS 15G'),
            ('Guloseimas', 'TRENTO BRANCO DARK 29G'),
            ('Guloseimas', 'FINI BEIJOS 80G'),
            ('Guloseimas', 'SNICKERS DARK'),
            ('Guloseimas', 'TRENTO MASSIMO DARK'),
            ('Guloseimas', 'TRIDENT X SENSES MENTA 54G'),
            ('Guloseimas', 'TRIDENT X SENSES HORTELA 54G'),
            ('Guloseimas', 'FINI MINHOCAS 15G'),
            ('Guloseimas', 'BEIJO DE MOÇA DOCES VIEIRA'),
            ('Guloseimas', 'TRENTO WAFER DARK'),
            ('Guloseimas', 'BARRINHA BAUDUCCO CHOCOLATE'),
            ('Guloseimas', 'PETTIZ AMENDOIM CROCANTE 120G'),
            ('Guloseimas', 'BANANINHA PALMITAL TRADICIONAL'),
            ('Guloseimas', 'BARRINHA GOIABA BAUDUCCO - 30g'),
            ('Guloseimas', 'FINI BANANAS 80G'),
            ('Guloseimas', 'JUJUBA IOGURTE GOMUTCHO'),
            ('Guloseimas', 'TRENTO TORTA DE LIMÃO'),
            ('Guloseimas', 'PAÇOQUITA ZERO COM AVEIA'),
            ('Guloseimas', 'TRENTO MASSIMO BRANCO COM COOKIES'),
            ('Guloseimas', 'TRENTO MASSIMO NUTS'),
            ('Guloseimas', 'BATON BRANCO'),
            ('Guloseimas', 'PIPOCA DOCE OK 90G'),
            ('Guloseimas', 'TUBIN AVELA'),
            ('Guloseimas', 'CHOCOLATE AO LEITE'),
            ('Guloseimas', 'TRENTO CHOCOLATE PECCIN 29G'),
            ('Guloseimas', 'AMENDOIM MENDORATO 70G'),
            ('Guloseimas', 'BISCOITO CREAM CRACKER'),
            ('Guloseimas', 'SNICKERS DUPLO CHOCOLATE'),
            ('Guloseimas', 'PRESTIGIO DOCE DE LEITE'),
            ('Guloseimas', 'COOKIES CHOCOLATE BAUDUCCO 60g - 60G'),
            ('Guloseimas', 'CHOCOLATE TALENTO AVELAS 85G'),
            ('Guloseimas', 'PIPOCA MAGRELA DOCE MELADO'),
            ('Guloseimas', 'SNICKERS PE DE MOLEQUE'),
            ('Iogurte', 'DANONE GREGO TRADICIONAL 90G'),
            ('Iogurte', 'DANONE GREGO FRUTAS VERMELHAS - 90G'),
            ('Iogurte', 'IOGURTE GREGO MORANGO PENSE Z 100G'),
            ('Iogurte', 'IOGURTE NATURAL DANONE INTEGRAL 160G'),
            ('Iogurte', 'DANONE LÍQUIDO VITAMINAS DE FRUTAS 170G'),
            ('Iogurte', 'IOGURTE LIQUIDO DANONE MORANGO'),
            ('Iogurte', 'IOGURTE GREGO TRADICIONAL PENSE Z 100G'),
            ('Iogurte', 'IOGURTE GREGO MARACUJA PENSE Z 100G'),
            ('Iogurte', 'IOGURTE DESNATADO'),
            ('Iogurte', 'ACTIVIA CAFE DA MANHA AMARANTO E MAMAO 170G'),
            ('Iogurte', 'ITAMBÉ GREGO TRADICIONAL 90g'),
            ('Iogurte', 'SOBREMESA CHOCOLATE COM CHANTILLY ITAMBE 100G'),
            ('Iogurte', 'IOGURTE PARCIALMENTE DESNATADO MORANGO 170G'),
            ('Iogurte', 'ACTIVIA CAFE DA MANHA QUINOA 170G'),
            ('Iogurte', 'ACTIVIA CAFE DA MANHA LINHAÇA 170G'),
            ('Iogurte', 'BATAVO NATURAL DESNATADO 150G'),
            ('Iogurte', 'IOGURTE MORANGO DANONINHO 100G'),
            ('Iogurte', 'NATURAL MILK INTEGRAL 170g'),
            ('Iogurte', 'IOGURTE DESNATADO ITAMBE 170G'),
            ('Iogurte', 'IOGURTE ITAMBE NATURAL INTEGRAL 170G'),
            ('Iogurte', 'IOGURTE ITAMBE VITAMINA COM CEREAL 170G'),
            ('Iogurte', 'IOGURTE GREGO MORANGO BATAVO 100G'),
            ('Iogurte', 'IOGURTE FRUTAS VERMELHAS ITAMBE 170G'),
            ('Iogurte', 'BATAVO NATURAL INTEGRAL 160G'),
            ('Iogurte', 'PUDIM BATAVO 100G'),
            ('Iogurte', 'IOGURTE BATAVO GREGO TRADICIONAL 100G'),
            ('Iogurte', 'IOGURTE CENOURA LARANJA E MEL 170G'),
            ('Iogurte', 'LEITE FERMENTADO ITAMBE ZERO LACTOSE'),
            ('Iogurte', 'IOGURTE NESTLE MORANGO'),
            ('Iogurte', 'IOGURTE NATURAL MILK INTEGRAL COPO 170G'),
            ('Iogurte', 'IOGURTE LIQUIDO ACTIVIA MORANGO GARRAFA 150G'),
            ('Iogurte', 'IOGURTE PARCIALMENTE DESNATADO BANANA MACA E CEREAL 170G'),
            ('Iogurte', 'PUDIM DE LEITE ITAMBE 100G'),
            ('Iogurte', 'IOGURTE DESNATADO COCO ZERO LACTOSE 220G'),
            ('Iogurte', 'IOGURTE LIQUIDO MORANGO ITAMBE 170G'),
            ('Iogurte', 'IOGURTE LIQUIDO ACTIVIA AMEIXA GARRAFA 150G'),
            ('Iogurte', 'BATAVO NATURAL DESNATADO 160G'),
            ('Iogurte', 'IOGURTE CENOURA LARANJA E MEL 160G'),
            ('Iogurte', 'IOGURTE BATAVO MORANGO 170G'),
            ('Iogurte', 'ITAMBÉ GREGO MORANGO 90g'),
            ('Iogurte', 'IOGURTE DESNATADO BATAVO PENSE ZERO 100g'),
            ('Iogurte', 'IOGURTE GREGO TRADICIONAL 450G'),
            ('Iogurte', 'IOGURTE BATAVO BANANA MAÇA E CEREAL 170G'),
            ('Iogurte', 'DANONE GREGO INTEGRAL'),
            ('Iogurte', 'NESTLE VITAMINA DE FRUTAS 170G'),
            ('Iogurte', 'IOGURTE BATIDO E AVEIA'),
            ('Iogurte', 'IOGURTE ITAMBÉ LÍQUIDO VITAMINA C/CEREAL 170g'),
            ('Líquidos', 'NESCAU 180ML'),
            ('Líquidos', 'DAMARE KIDS CHOCOLATE 200ML'),
            ('Pratos', 'FRANGO SICILIANO 350G MNA'),
            ('Pratos', 'STROGONOFF DE CARNE 450g MNA'),
            ('Pratos', 'PENNE A BOLONHESA 400g MNA'),
            ('Pratos', 'PARMEGIANA DE FRANGO COM SPAGHET NA MANTEIGA KTM'),
            ('Pratos', 'STROGONOFF DE FRANGO 450g MNA'),
            ('Pratos', 'FILE DE FRANGO COM LEGUMES 340g MNA'),
            ('Pratos', 'PATINHO FIT 350G MNA'),
            ('Pratos', 'ESCONDIDINHO DE FRANGO 400g MNA'),
            ('Pratos', 'PERNIL SUÍNO AO MOLHO BARBECUE DA CASA BATATA DO REINO E ARROZ INTEGRAL KTM'),
            ('Pratos', 'CARNE DE PANELA COM BATATA DOCE E ARROZ INTEGRAL KTM'),
            ('Pratos', 'FRANGO CASEIRO 350g MNA'),
            ('Pratos', 'ESCONDIDINHO MAROMBA DE FRANGO KTM'),
            ('Pratos', 'FEIJOADA 450G MNA'),
            ('Pratos', 'PATINHO COM ARROZ E FEIJAO 350G MNA'),
            ('Pratos', 'CARNE DESFIADA COM LEGUMES AO MOLHO MADEIRA, AIPIM COZIDO COM MANTEIGA KTM'),
            ('Pratos', 'FRANGO GUADALAJARA, ACOMPANHADO DE BATATA DO REINO E ARROZ INTEGRAL KTM'),
            ('Pratos', 'PEITO DE FRANGO NA CHAPA, EM CROSTA DE TAPIOCA, ACOMPANHADO DE PURÊ DE BANANA DA TERRA E ARROZ INTEGRAL KTM'),
            ('Pratos', 'NHOQUE DE BATATA - 300G'),
            ('Pratos', 'FILEZINHO DE FRANGO AO MOLHO FERRUGEM, ACOMPANHADO DE ARROZ INTEGRAL KTM'),
            ('Pratos', 'CORTADINHO DE CARNES COM LEGUMES, ACOMPANHADO DE ARROZ MINI ALMONDEGAS DE LEGUMES KTM'),
            ('Pratos', 'MINI POLPETONE DE CARNE - 300G'),
            ('Pratos', 'FILE DE FRANGO AO MOLHO PESTO DE MANJERICAO COM LINHAÇA KTM'),
            ('Pratos', 'PALETA BOVINA COZIDA E ASSADA COM LEGUMES, ACOMPANHADA DE ARROZ ORIENTAL E TUTU DE FEIJÃO KTM'),
            ('Pratos', 'STROGONOFF DE CARNE, ARROZ BRANCO E BATATA ASSADA CUBOS - 300g'),
            ('Pratos', 'LASANHA BOLONHESA 300G'),
            ('Pratos', 'ASSADO DE BOI, ACOMPANHADO DE MIX DE LEGUMES AO FORNO KTM'),
            ('Pratos', 'KAFTA DE FRANGO FIT, COM ABOBORA ASSADA - 300G'),
            ('Pratos', 'ST PETER AO CREME DE COCO - 300G'),
            ('Pratos', 'ESCONDIDINHO MAROMBA DE FRANGO, ACOMPANHADO DE MIX DE LEGUMES ASSADOS KTM'),
            ('Pratos', 'FRANGO DESFIADO - 300G'),
            ('Pratos', 'PICADINHO DE CARNE - 300G'),
            ('Pratos', 'PANQUECA DE FRANGO - 300G'),
            ('Pratos', 'LASANHA PESTO 300G'),
            ('Pratos', 'FEIJOADA LIGHT - 300G'),
            ('Pratos', 'MASSA ITALIANA A BOLANHESA 300G'),
            ('Pratos', 'TIRAS DE FRANGO GRELHADAS LIGHT - 300G'),
            ('Pratos', 'ISCAS DE FILET A PARMEGIANA - 300g'),
            ('Pratos', 'FILE A PARMEGIANA 400G'),
            ('Pratos', 'LADO A LADO (CARNE COZIDA E AIPIM), ACOMPANHADO DE ARROZ INTEGRAL KTM'),
            ('Pratos', 'PALETA BOVINA DESFIADA COM VAGEM KTM'),
            ('Pratos', 'POLPETTINE COM PURÊ DE BATATA 300G'),
            ('Pratos', 'LASANHA POLLO SPINAFRE 300G'),
            ('Pratos', 'PARMEGIANA DE FRANGO - 400g MNA'),
            ('Pratos', 'SPAGHETTI DE ABOBRINHA VEGGIE LIGHT AO POMODORO - 300g'),
            ('Pratos', 'FRANGO THAI - 300g'),
            ('Pratos', 'PANQUECA DE BRÓCOLIS E COUVE-FLOR AO MOLHO DE QUEIJO KTM'),
            ('Pratos', 'LADO A LADO (CARNE COZIDA E AIPIM), ACOMPANHADO DE ARROZ INTEGRAL'),
            ('Pratos', 'RAGU DE CARNE'),
            ('Pratos', 'FRANGO XADREZ 350g MNA'),
            ('Pratos', 'ISCAS DE FRANGO A PARMEGIANA - 300g'),
            ('Pratos', 'TORTA DE PEIXE COM DE PURÊ DE BATATA DOCE KTM'),
            ('Pratos', 'CARNE SECA COM PURE DE ABOBORA - 300G'),
            ('Pratos', 'ESCALOPE AO CAPIM SANTO 310g MNA'),
            ('Pratos', 'RONDELI DE QUEIJO AO MOLHO ROSE - 300G'),
            ('Pratos', 'ESCONDIDIM CHARQUE 400G'),
            ('Pratos', 'PENNE A BOLONHESA 300G'),
            ('Pratos', 'BOBÓ DE FRANGO, ACOMPANHADO DE ARROZ INTEGRAL COM LEGUMES KTM'),
            ('Pratos', 'ESCONDIDINHO DE CARNES KTM'),
            ('Pratos', 'QUICHE DE FRANGO COM ARROZ KTM'),
            ('Pratos', 'FEIJOADA CARIOCA'),
            ('Pratos', 'LINGUINI COM TIRAS DE PEITO DE FRANGO 300G'),
            ('Pratos', 'PENNE A BOLONHESA 400g'),
            ('Pratos', 'RAVIOLI DE MOZZARELA AO MOLHO SUGO - 300G'),
            ('Pratos', 'ESCONDIDIM FRANGO 400G'),
            ('Pratos', 'PARMEGGIANA DE FRANGO'),
            ('Pratos', 'CORTES DE FRANGO AO MOLHO DE LARANJA 400G KTM'),
            ('Pratos', 'FILE DE COXA DE FRANGO AO MOLHO DE CERVEJA'),
            ('Pratos', 'STROGONOFFINHO DE FRANGO - 300G'),
            ('Pratos', 'ESCONDIDINHO DE FRANGO 400g'),
            ('Pratos', 'FEIJOADA CARIOCA 400G'),
            ('Pratos', 'FRANGO XADREZ COM BATATA DO REINO KTM'),
            ('Pratos', 'RAGU DE CARNE - 300G'),
            ('Pratos', 'FILE DE FRANGO COM LEGUMES 340g'),
            ('Pratos', 'TILAPIA GRELHADA AO MOLHO DE MARACUJA YOU'),
            ('Pratos', 'FRANGO DESOSSADO ASSADO YOU'),
            ('Pratos', 'FRICASSÈ DE FRANGO, ACOMPANHADO DE ARROZ INTEGRAL COLORIDO KTM'),
            ('Pratos', 'LASANHA PESTO 300G ING'),
            ('Pratos', 'NHOQUE DE ESPINAFRE E RICOTA'),
            ('Pratos', 'NHOQUE DE ESPINAFRE E RICOTA - 300G'),
            ('Pratos', 'PATINHO COM ARROZ E FEIJAO 350G'),
            ('Pratos', 'PATINHO FIT 350G'),
            ('Pratos', 'PEITO DE FRANGO GRELHADO COM LEGUMES YOU'),
            ('Pratos', 'ESCONDIDINHO DE CARNE MOIDA E ABOBORA YOU'),
            ('Pratos', 'LASANHA DE FRANGO'),
            ('Pratos', 'LASANHA ESPECIAL DE FRANGO 400G'),
            ('Pratos', 'MRT - PARMEGIANA DE FRANGO - 400g'),
            ('Pratos', 'STROGONOFF DE FRANGO, ARROZ BRANCO, BATATA CUBOS ASSADA'),
            ('Pratos', 'CANJA - 400g'),
            ('Pratos', 'PERNIL SUÍNO AO MOLHO MADEIRA COM PASSAS KTM'),
            ('Pratos', 'CREME DE MACAXEIRA C/ CHARQUE - 400g'),
            ('Pratos', 'ESCALOPINHO DE CARNE COM ABOBORA KTM'),
            ('Pratos', 'ESCONDIDIM COSTELA 400G'),
            ('Pratos', 'FRICASSE DE FRANGO 300g MNA'),
            ('Pratos', 'OMELETE DE LEGUMES COM RICOTA KTM'),
            ('Pratos', 'PANQUECA DE AVEIA E FRANGO YOU'),
            ('Pratos', 'QUIABADA NORDESTINA, ACOMPANHADA DE ARROZ INTEGRAL COLORIDO E FEIJÃO CASEIRO KTM'),
            ('Pratos', 'TORTA DE BANANA DA TERRA, ACOMPANHADA DE MIX LEGUMES KTM'),
            ('Pratos', 'SOPA DE CARNE - 400g'),
            ('Pratos', 'STROGONOFFINHO DE CARNE'),
            ('Pratos', 'TRIGOSTOSO DE FRANGO'),
            ('Pratos', 'PENNE AO MOLHO PESTO DE MANJERICÃO C/ CASTANHAS (VEGETARIANO)'),
            ('Pratos', 'RAVIOLI DE CARNE AO MOLHO SUGO - 300g'),
            ('Pratos', 'ROLINHOS DE FRANGO AO AÇAFRÃO RECHEADOS COM LEGUMES KTM'),
            ('Pratos', 'CARNE DO SOL COM PURE DE AIPIM KTM'),
            ('Pratos', 'MIGNON AO MOLHO MADEIRA - 350g MNA'),
            ('Pratos', 'PEITO DE FRANGO AO MOLHO PESTO DE TOMATES COM CASTANHAS KTM'),
            ('Pratos', 'POLPETONES DE CARNE AO SUGO KTM'),
            ('Pratos', 'QUICHE DE CARNES 400G'),
            ('Pratos', 'FILÉ DE FRANGO AO MOLHO 3 QUEIJOS KTM'),
            ('Pratos', 'ROCAMBOLE DE PEIXE, AOCMPANHADO DE ARROZ INTEGRAL COM COUVE KTM'),
            ('Pratos', 'STROGONOFF DE FRANGO 450g'),
            ('Pratos', 'STROGONOFFINHO DE CARNE - 300G'),
            ('Pratos', 'CAPONATA VEGGIE - 300G'),
            ('Pratos', 'ESCABECHE DE MERLUZA KTM'),
            ('Pratos', 'FIGADO AO MOLHO DE TOMATES, ACOMPANHADO DE ARROZ INTEGRAL COM LEGUMES KTM'),
            ('Pratos', 'FILÉ DE FRANGO AO MOLHO MADEIRA COM PURE KTM'),
            ('Pratos', 'FRANGO TROPICAL, ACOMPANHADO DE ARROZ INTEGRAL E GRÃO DE BICO KTM'),
            ('Pratos', 'LINGUINNI A BOLOGNESA'),
            ('Pratos', 'MRT - PARMEGIANA DE CARNE - 400g'),
            ('Pratos', 'PARMEGIANA DE CARNE - 400g MNA'),
            ('Pratos', 'PENNE A BOLONHESA 300GR'),
            ('Pratos', 'STROGONOFF DE CARNE 450g'),
            ('Pratos', 'BATATA RECHEADA CARNE + PROTEÍNA'),
            ('Pratos', 'CALDO VERDE - 400g'),
            ('Pratos', 'COMIDA BAIANA COMPLETA COM XIMXIM DE GALINHA'),
            ('Pratos', 'CORTADINHO DE CARNE COM LEGUMES KTM'),
            ('Pratos', 'FEIJOADA 450G'),
            ('Pratos', 'FILÉ DE PEITO DE FRANGO EMPANADO COM ESPINAFRE KTM'),
            ('Pratos', 'FRANGUINHO DESFIADO'),
            ('Pratos', 'MINI PENNE COM ALMONDEGAS AO SUGO - 300G'),
            ('Pratos', 'MRT - MIGNON AO MOLHO MADEIRA - 350g'),
            ('Pratos', 'OMELETE DE FRANGO COM LEGUMES KTM'),
            ('Pratos', 'PENNE AO QUATRO QUEIJOS 300G'),
            ('Pratos', 'QUICHE DE MILHO VERDE COM CREME DE RICOTA, ACOMPANHADO DE BRÓCOLIS KTM'),
            ('Pratos especiais', 'BOBO DE CAMARAO 400g MNA'),
            ('Pratos especiais', 'GUISADINHO DE CARNE 450g MNA'),
            ('Pratos especiais', 'SALMAO AO MARACUJA 350g MNA'),
            ('Pratos especiais', 'ESCONDIDINHO DE CARNE DE SOL 400G MNA'),
            ('Pratos especiais', 'ESCONDIDINHO DE CHARQUE 450g MNA'),
            ('Pratos especiais', 'RISOTO DE SALMAO 350g MNA'),
            ('Pratos especiais', 'CAMARAO PRIMAVERA 350g MNA'),
            ('Pratos especiais', 'PENNE QUATRO QUEIJOS 350g MNA'),
            ('Refrigerantes', 'COCA COLA ZERO PET 200ML'),
            ('Refrigerantes', 'COCA COLA PET 200ML'),
            ('Refrigerantes', 'GUARANA ANTARCTICA ZERO PET - 200ML'),
            ('Refrigerantes', 'PEPSI BLACK PET 200ML'),
            ('Refrigerantes', 'GUARANA ANTARCTICA PET - 200ML'),
            ('Refrigerantes', 'GUARANA ANTARCTICA DIET LATA - 350ML'),
            ('Refrigerantes', 'COCA COLA LATA - 220ML'),
            ('Refrigerantes', 'GUARANA ANTARCTICA LATA - 350ML'),
            ('Refrigerantes', 'FANTA LARANJA GARRAFA 200ML'),
            ('Refrigerantes', 'COCA COLA ZERO - 220ML'),
            ('Refrigerantes', 'COCA COLA ZERO LATA - 350ML'),
            ('Refrigerantes', 'FANTA LARANJA 350ML'),
            ('Refrigerantes', 'COCA COLA LATA 350ML'),
            ('Refrigerantes', 'FANTA LARANJA 220ml LATA - 220ML'),
            ('Refrigerantes', 'COCA COLA LATA - 350ML'),
            ('Refrigerantes', 'COCA COLA ZERO GARRAFA 250ml'),
            ('Refrigerantes', 'COCA COLA - 200ML'),
            ('Refrigerantes', 'COCA COLA GARRAFA - 250ML'),
            ('Refrigerantes', 'PEPSI BLACK PET 200M'),
            ('Refrigerantes', 'SPRITE 220ML'),
            ('Sucos', 'SUCO UVA E MAÇÃ NATURAL ONE - 180ML'),
            ('Sucos', 'SUCO LARANJA E MAÇÃ NATURAL ONE - 180ML'),
            ('Sucos', 'SUCO DE MAÇA YAKULT 200ML'),
            ('Sucos', 'NATURAL ONE MAÇA - 180ML'),
            ('Sucos', 'SUCO DOCE MEL MARACUJA 200ML'),
            ('Sucos', 'SUCO LARANJA MARATA 200ML'),
            ('Sucos', 'SUCO UVA MARATA 200ML'),
            ('Sucos', 'SUCO DOCE MEL GOIABA 200ML'),
            ('Sucos', 'SUCO DOCE MEL ACEROLA 200ML'),
            ('Sucos', 'SUCO PESSEGO MARATA 200ML'),
            ('Sucos', 'SUCO GOIABA MARATA 200ML'),
            ('Sucos', 'SUCO DOCE MEL CAJU 200ML'),
            ('Sucos', 'SUCO NATURAL ONE AMBIENTE 900ML'),
            ('Sucos', 'SUCO TANGERINA MARATA 200ML'),
            ('Água', 'AGUA MINERAL PETROPOLIS COM GAS 500ML'),
            ('Água', 'AGUA MINERAL INDAIA 330ml - 330ml'),
            ('Água', 'AGUA MINERAL SCHIN 500ML'),
        ]
        for _cat, _nome in _seed:
            db.execute(
                "INSERT INTO estoque_revenda (categoria, nome, unidade, estoque_atual, estoque_minimo, pdv) VALUES (?,?,?,?,?,?)",
                (_cat, _nome, 'un', 0, 0, 'Central')
            )
        db.commit()

    if request.method == 'POST':
        acao = request.form.get('acao')
        if acao == 'add':
            cat_val = request.form.get('categoria', '').strip()
            if cat_val == '__nova__':
                cat_val = request.form.get('nova_categoria', '').strip()
            if cat_val:
                cur = db.execute(
                    'INSERT INTO estoque_revenda (categoria, subcategoria, nome, unidade, estoque_atual, estoque_minimo) VALUES (?,?,?,?,?,?)',
                    (cat_val,
                     request.form.get('subcategoria', '').strip() or None,
                     ' '.join(request.form.get('nome', '').split()).upper(),
                     request.form.get('unidade', 'un').strip(),
                     float(request.form.get('estoque_atual') or 0),
                     float(request.form.get('estoque_minimo') or 0))
                )
                _salvar_preco_revenda(db, cur.lastrowid, _ler_preco(request.form.get('preco')),
                                      request.form.get('fornecedor'))
                db.commit()
                flash('Produto cadastrado.', 'success')
        elif acao == 'atualizar':
            db.execute(
                'UPDATE estoque_revenda SET estoque_atual=? WHERE id=?',
                (float(request.form.get('estoque_atual') or 0), int(request.form.get('id')))
            )
            db.commit()
        elif acao == 'atualizar_min':
            db.execute(
                'UPDATE estoque_revenda SET estoque_minimo=? WHERE id=?',
                (float(request.form.get('estoque_minimo') or 0), int(request.form.get('id')))
            )
            db.commit()
        elif acao == 'atualizar_preco':
            _salvar_preco_revenda(db, int(request.form.get('id')), _ler_preco(request.form.get('preco')),
                                  request.form.get('fornecedor'))
            db.commit()
        elif acao == 'renomear' and pdv == 'central':
            item = db.execute('SELECT nome FROM estoque_revenda WHERE id=?',
                              (int(request.form.get('id')),)).fetchone()
            novo = ' '.join((request.form.get('nome') or '').split()).upper()
            if item and novo and novo != item['nome']:
                outro = db.execute("SELECT 1 FROM estoque_revenda WHERE pdv='Central' AND nome=? AND id<>?",
                                   (novo, int(request.form.get('id')))).fetchone()
                if outro:
                    flash(f'Já existe um produto chamado {novo}.', 'danger')
                else:
                    # o nome liga o Central às linhas dos PDVs e ao planograma: muda em todos
                    db.execute('UPDATE estoque_revenda SET nome=? WHERE nome=?', (novo, item['nome']))
                    try:
                        db.execute('UPDATE OR REPLACE oc_referencia SET produto=? WHERE produto=?', (novo, item['nome']))
                    except Exception:
                        pass
                    db.commit()
                    flash(f"{item['nome']} renomeado para {novo}.", 'success')
        elif acao == 'alternar_ativo' and pdv == 'central':
            item = db.execute('SELECT nome, ativo FROM estoque_revenda WHERE id=?',
                              (int(request.form.get('id')),)).fetchone()
            if item:
                novo = 0 if item['ativo'] else 1
                # vale para o Central e para todos os PDVs
                db.execute('UPDATE estoque_revenda SET ativo=? WHERE nome=?', (novo, item['nome']))
                db.commit()
                if novo:
                    flash(f"{item['nome']} reativado.", 'success')
                else:
                    flash(f"{item['nome']} desativado. Para ver de novo, escolha Status → Inativos.", 'success')
        elif acao == 'excluir':
            db.execute('DELETE FROM historico_precos_revenda WHERE produto_id=?', (int(request.form.get('id')),))
            db.execute('DELETE FROM estoque_revenda WHERE id=?', (int(request.form.get('id')),))
            db.commit()
            flash('Item removido.', 'success')
        db.close()
        return redirect(url_for('estoque_pdv', pdv=pdv))

    rows = db.execute(
        "SELECT * FROM estoque_revenda WHERE (ativo=1 OR ?) AND pdv=? ORDER BY categoria COLLATE NOCASE, nome COLLATE NOCASE",
        (pdv == 'central', pdv_label)
    ).fetchall()
    n_forn = {}
    if pdv == 'central':
        import compras_pedidos as _ocp
        _ocp.init_tables(db)
        n_forn = _ocp.contar_fornecedores(db)
    forn_todos = []
    if pdv == 'central':
        vistos = {}
        for r in db.execute('''SELECT fornecedor FROM oc_pedidos UNION ALL SELECT fornecedor FROM estoque_revenda
                               UNION ALL SELECT fornecedor FROM oc_forn_extra'''):
            if r[0] and r[0].strip():
                vistos.setdefault(r[0].strip().upper(), r[0].strip())
        forn_todos = sorted(vistos.values(), key=str.upper)
    db.close()

    from collections import OrderedDict
    itens_por_cat = OrderedDict()
    for r in rows:
        d = dict(r)
        d['_baixo'] = bool(d['ativo'] and d.get('estoque_minimo') and (d.get('estoque_atual') or 0) < d['estoque_minimo'])
        itens_por_cat.setdefault(d['categoria'], []).append(d)
    cats = list(itens_por_cat.keys())
    itens = [dict(r) for r in rows]
    return render_template('estoque_revenda.html', itens=itens, itens_por_cat=itens_por_cat, cats=cats,
                           pdv=pdv, pdv_label=pdv_label, pdv_color=pdv_color, n_forn=n_forn,
                           fornecedores_todos=forn_todos)


@app.route('/estoque-consolidado')
def estoque_consolidado():
    db = get_db()
    # ensure table/column exists
    try:
        db.execute("ALTER TABLE estoque_revenda ADD COLUMN pdv TEXT DEFAULT 'Central'")
        db.commit()
    except Exception:
        pass
    rows = db.execute(
        "SELECT categoria, nome, pdv, estoque_atual FROM estoque_revenda WHERE ativo=1 ORDER BY categoria COLLATE NOCASE, nome COLLATE NOCASE"
    ).fetchall()
    db.close()
    from collections import OrderedDict
    PDVS = ['Central', 'Amaro', 'Portugues', 'Izabel']
    cats_produtos = OrderedDict()
    for r in rows:
        cat  = r['categoria']
        nome = r['nome']
        pdv_r = r['pdv'] or 'Central'
        qty  = r['estoque_atual'] or 0
        cats_produtos.setdefault(cat, OrderedDict())
        if nome not in cats_produtos[cat]:
            cats_produtos[cat][nome] = {p: 0 for p in PDVS}
        if pdv_r in PDVS:
            cats_produtos[cat][nome][pdv_r] += qty
    return render_template('estoque_consolidado.html', cats_produtos=cats_produtos, pdvs=PDVS)


_BASE_INVENTARIO = date(2026, 9, 25)


@app.route('/estoque-reposicao')
def estoque_reposicao():
    from collections import OrderedDict, defaultdict
    db = get_db()
    rows = db.execute(
        "SELECT categoria, nome, pdv, estoque_atual, estoque_minimo FROM estoque_revenda WHERE ativo=1"
    ).fetchall()
    db.close()

    PDVS = ['Amaro', 'Portugues', 'Izabel']

    # Organiza: {nome: {pdv: {atual, minimo}}}
    produtos = defaultdict(lambda: {'Central': {'atual': 0, 'minimo': 0}, **{p: {'atual': 0, 'minimo': 0} for p in PDVS}})
    categorias = {}
    for r in rows:
        produtos[r['nome']][r['pdv']] = {'atual': r['estoque_atual'] or 0, 'minimo': r['estoque_minimo'] or 0}
        if r['pdv'] == 'Central':
            categorias[r['nome']] = r['categoria']

    # Calcula déficits e aloca estoque do Central — resultado pivotado por produto
    # envios_pivot:  {cat: [{nome, enviar:{pdv:qty}, total_enviar}]}
    # compras_pivot: {cat: [{nome, comprar:{pdv:qty}, total_comprar, central_atual}]}
    envios_pivot  = OrderedDict()
    compras_pivot = OrderedDict()

    for nome, locs in sorted(produtos.items(), key=lambda x: (categorias.get(x[0], ''), x[0])):
        cat = categorias.get(nome, 'Sem categoria')
        central_disp = locs['Central']['atual']
        row_env = {p: 0 for p in PDVS}
        row_cmp = {p: 0 for p in PDVS}

        for pdv in PDVS:
            deficit = locs[pdv]['minimo'] - locs[pdv]['atual']
            if deficit <= 0:
                continue
            enviar  = min(deficit, max(central_disp, 0))
            comprar = deficit - enviar
            central_disp -= enviar
            row_env[pdv] = enviar
            row_cmp[pdv] = comprar

        total_env = sum(row_env.values())
        total_cmp = sum(row_cmp.values())

        if total_env > 0:
            envios_pivot.setdefault(cat, []).append({
                'nome': nome, 'por_pdv': row_env, 'total': total_env,
                'atual': {p: locs[p]['atual'] for p in PDVS},
                'minimo': {p: locs[p]['minimo'] for p in PDVS},
            })
        if total_cmp > 0:
            compras_pivot.setdefault(cat, []).append({
                'nome': nome, 'por_pdv': row_cmp, 'total': total_cmp,
                'central': locs['Central']['atual'],
                'atual': {p: locs[p]['atual'] for p in PDVS},
                'minimo': {p: locs[p]['minimo'] for p in PDVS},
            })

    total_envios = sum(len(v) for v in envios_pivot.values())
    total_compras = sum(len(v) for v in compras_pivot.values())
    return render_template('estoque_reposicao.html',
                           envios_pivot=envios_pivot, compras_pivot=compras_pivot,
                           pdvs=PDVS, hoje=date.today(),
                           total_envios=total_envios, total_compras=total_compras)


@app.route('/estoque-semana/<pdv>', methods=['GET', 'POST'])
def estoque_semana(pdv):
    from datetime import timedelta
    from collections import defaultdict, OrderedDict
    pdv = pdv.lower()
    pdv_label = _PDV_LABELS.get(pdv)
    if not pdv_label:
        return redirect(url_for('estoque_semana', pdv='central'))
    pdv_color = _PDV_COLORS.get(pdv, '1a3a5c')

    db = get_db()
    db.execute('''CREATE TABLE IF NOT EXISTS movimentos_pdv (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pdv TEXT NOT NULL,
        produto_nome TEXT NOT NULL,
        data TEXT NOT NULL,
        tipo TEXT NOT NULL,
        quantidade REAL NOT NULL DEFAULT 0,
        criado_em DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    db.commit()

    if request.method == 'POST':
        acao = request.form.get('acao')
        if acao == 'add':
            db.execute(
                'INSERT INTO movimentos_pdv (pdv, produto_nome, data, tipo, quantidade) VALUES (?,?,?,?,?)',
                (pdv_label,
                 request.form.get('produto_nome', '').strip(),
                 request.form.get('data', '').strip(),
                 request.form.get('tipo', '').strip(),
                 float(request.form.get('quantidade') or 0))
            )
            db.commit()
        elif acao == 'del':
            db.execute('DELETE FROM movimentos_pdv WHERE id=? AND pdv=?',
                       (int(request.form.get('id')), pdv_label))
            db.commit()
        db.close()
        return redirect(url_for('estoque_semana', pdv=pdv))

    # 7 dias a partir do inventário base
    days = [_BASE_INVENTARIO + timedelta(days=i) for i in range(7)]
    day_strs = [d.isoformat() for d in days]

    # Produtos base para este PDV
    produtos = db.execute(
        "SELECT id, nome, categoria, estoque_atual FROM estoque_revenda WHERE pdv=? AND ativo=1 ORDER BY categoria COLLATE NOCASE, nome COLLATE NOCASE",
        (pdv_label,)
    ).fetchall()

    # Todos movimentos do período
    movimentos = db.execute(
        "SELECT id, produto_nome, data, tipo, quantidade FROM movimentos_pdv WHERE pdv=? AND data >= ? AND data <= ?",
        (pdv_label, day_strs[0], day_strs[-1])
    ).fetchall()

    db.close()

    # Índice: {nome: {data: {entrada: x, venda: x}}}
    mov_idx = defaultdict(lambda: defaultdict(lambda: {'entrada': 0.0, 'venda': 0.0}))
    mov_list = defaultdict(list)  # {(nome, data): [movimentos]}
    for m in movimentos:
        mov_idx[m['produto_nome']][m['data']][m['tipo']] += m['quantidade']
        mov_list[(m['produto_nome'], m['data'])].append({'id': m['id'], 'tipo': m['tipo'], 'quantidade': m['quantidade']})

    # Montar linhas com saldo acumulado
    cats_rows = OrderedDict()
    for p in produtos:
        nome = p['nome']
        cat  = p['categoria']
        saldo_base = p['estoque_atual'] or 0
        saldo = saldo_base
        dias = []
        for d_str in day_strs:
            entrada = mov_idx[nome][d_str]['entrada']
            venda   = mov_idx[nome][d_str]['venda']
            saldo   = saldo + entrada - venda
            dias.append({
                'data': d_str,
                'entrada': entrada,
                'venda': venda,
                'saldo': saldo,
                'movs': mov_list.get((nome, d_str), []),
            })
        cats_rows.setdefault(cat, []).append({
            'nome': nome,
            'saldo_base': saldo_base,
            'dias': dias,
        })

    nomes_pdv = [p['nome'] for p in produtos]
    return render_template('estoque_semana.html',
                           pdv=pdv, pdv_label=pdv_label, pdv_color=pdv_color,
                           days=days, cats_rows=cats_rows, nomes_pdv=nomes_pdv,
                           base_date=_BASE_INVENTARIO)


# Outros = preparado na hora, nao fica em estoque (nao aparece nas telas Cozinha nem Central)
LOCAIS_ESTOQUE = ('Cozinha', 'Central', 'Ambos', 'Outros')


@app.route('/estoque/cozinha', endpoint='estoque_cozinha')
def estoque_cozinha():
    return alertas(local='cozinha')


@app.route('/estoque/central', endpoint='estoque_central_pagina')
def estoque_central_pagina():
    return alertas(local='central')


@app.route('/estoque/outros', endpoint='estoque_outros')
def estoque_outros():
    return alertas(local='outros')


CATEGORIAS_DOC = ('Empresa', 'Alvarás e Licenças', 'Certidões', 'Contratos', 'Outros')
DOC_AVISO_DIAS = 30


def _doc_do_form(f):
    nome = (f.get('nome') or '').strip()
    categoria = f.get('categoria') if f.get('categoria') in CATEGORIAS_DOC else 'Outros'
    link = (f.get('link') or '').strip()
    validade = (f.get('validade') or '').strip() or None
    observacao = (f.get('observacao') or '').strip() or None
    if link and '://' not in link:
        link = 'https://' + link
    if not nome:
        return None, 'Informe o nome do documento.'
    if not link.lower().startswith(('https://', 'http://')):
        return None, 'Cole o link do documento (começa com https://).'
    if validade:
        try:
            date.fromisoformat(validade)
        except ValueError:
            return None, 'Data de validade inválida.'
    return (nome, categoria, link, validade, observacao), None


@app.route('/documentacoes')
def documentacoes():
    db = get_db()
    linhas = db.execute('SELECT * FROM documentos ORDER BY nome COLLATE NOCASE').fetchall()
    db.close()
    hoje = (datetime.utcnow() - timedelta(hours=3)).date()
    docs = []
    for r in linhas:
        d = dict(r)
        d['situacao'], d['dias'], d['validade_br'] = 'sem', None, None
        if d['validade']:
            val = date.fromisoformat(d['validade'])
            d['dias'] = (val - hoje).days
            d['validade_br'] = val.strftime('%d/%m/%Y')
            d['situacao'] = 'vencido' if d['dias'] < 0 else ('vencendo' if d['dias'] <= DOC_AVISO_DIAS else 'ok')
        docs.append(d)
    grupos = [(c, [d for d in docs if d['categoria'] == c]) for c in CATEGORIAS_DOC]
    return render_template('documentacoes.html', grupos=grupos, categorias=CATEGORIAS_DOC, total=len(docs),
                           vencidos=sum(d['situacao'] == 'vencido' for d in docs),
                           vencendo=sum(d['situacao'] == 'vencendo' for d in docs))


@app.route('/documentacoes/salvar', methods=['POST'])
def documento_salvar():
    dados, erro = _doc_do_form(request.form)
    if erro:
        flash(erro, 'danger')
        return redirect(url_for('documentacoes'))
    doc_id = request.form.get('id', type=int)
    db = get_db()
    if doc_id:
        db.execute('UPDATE documentos SET nome=?, categoria=?, link=?, validade=?, observacao=? WHERE id=?', dados + (doc_id,))
    else:
        db.execute('INSERT INTO documentos (nome, categoria, link, validade, observacao, criado_em) VALUES (?,?,?,?,?,datetime("now","-3 hours"))', dados)
    db.commit(); db.close()
    flash(f'Documento "{dados[0]}" salvo.', 'success')
    return redirect(url_for('documentacoes'))


@app.route('/documentacoes/<int:id>/excluir', methods=['POST'])
def documento_excluir(id):
    db = get_db()
    db.execute('DELETE FROM documentos WHERE id=?', (id,))
    db.commit(); db.close()
    flash('Documento removido da lista. O arquivo continua no Google Drive.', 'success')
    return redirect(url_for('documentacoes'))


@app.route('/insumos/<int:id>/local', methods=['POST'])
def insumo_local(id):
    dados = request.json or {}
    loc = dados.get('local')
    if loc not in LOCAIS_ESTOQUE:
        return jsonify({'ok': False, 'erro': 'Local inválido'}), 400
    revisado = dados.get('revisado', True)
    db = get_db()
    db.execute('''UPDATE insumos SET local_estoque=?,
                  local_revisado_em = CASE WHEN ? THEN datetime("now","-3 hours") ELSE NULL END
                  WHERE id=?''', (loc, 1 if revisado else 0, id))
    row = db.execute('SELECT local_revisado_em FROM insumos WHERE id=?', (id,)).fetchone()
    db.commit(); db.close()
    return jsonify({'ok': True, 'revisado_em': row['local_revisado_em'] if row else None})


@app.route('/alertas')
def alertas(local=None):
    db = get_db()
    insumos = db.execute('''
        SELECT id, nome, unidade_uso, unidade_compra, qtd_por_embalagem,
               estoque_atual, estoque_central, estoque_minimo, fornecedor, local_estoque,
               local_revisado_em
        FROM insumos
        ORDER BY nome COLLATE NOCASE
    ''').fetchall()
    if local:
        alvo = local.capitalize()
        aceitos = (alvo,) if local == 'outros' else (alvo, 'Ambos')
        insumos = [i for i in insumos if (i['local_estoque'] or 'Cozinha') in aceitos]
    rows_f = db.execute('''
        SELECT ft.insumo_id, p.nome
        FROM ficha_tecnica ft
        JOIN produtos p ON p.id = ft.produto_id
        ORDER BY p.nome COLLATE NOCASE
    ''').fetchall()
    fichas_map = {}
    for r in rows_f:
        fichas_map.setdefault(r['insumo_id'], []).append(r['nome'])
    db.close()
    return render_template('alertas.html', insumos=insumos, fichas_map=fichas_map, local=local)

def count_alertas():
    try:
        db = get_db()
        n = db.execute('''SELECT COUNT(*) FROM insumos
                          WHERE estoque_minimo > 0 AND COALESCE(estoque_atual,0) < estoque_minimo''').fetchone()[0]
        db.close()
        return n
    except:
        return 0

@app.context_processor
def inject_alertas():
    try:
        db = get_db()
        n_ped = db.execute("SELECT COUNT(*) FROM pedidos WHERE status='aberto'").fetchone()[0]
        db.close()
    except Exception:
        n_ped = 0
    return dict(n_alertas=count_alertas(), n_pedidos_abertos=n_ped)

# ── Previsão de Produção ─────────────────────────────────────
def _norm_reg_name(s):
    import unicodedata as _ud, re as _re
    s = _ud.normalize('NFD', s or '')
    s = ''.join(c for c in s if _ud.category(c) != 'Mn')
    return _re.sub(r'\s+', ' ', s).upper().strip()

CONSOLIDADO_PATH = r'C:\Users\Selectus\Desktop\Analise Claude\Vendas diarias\Consolidado\Consolidado por PDV.xlsx'

def _ler_plano_producao():
    """Lê 'Plano Prod. Sem Feriado' abrindo Excel invisível para recalcular fórmulas."""
    try:
        return _ler_plano_via_com_fresh()
    except Exception:
        pass
    return _ler_plano_via_openpyxl_fallback()


def _ler_plano_via_com_fresh():
    """Abre Excel invisível, recalcula e lê — sempre a partir do arquivo em disco."""
    import win32com.client, pythoncom
    pythoncom.CoInitialize()
    xl = win32com.client.Dispatch("Excel.Application")
    xl.Visible = False
    xl.DisplayAlerts = False
    wb = None
    try:
        wb = xl.Workbooks.Open(CONSOLIDADO_PATH, ReadOnly=True, UpdateLinks=False)
        xl.CalculateFull()
        ws = wb.Sheets("Plano Prod. Sem Feriado")

        def _v(x):
            try: return float(x) if x is not None else 0.0
            except (TypeError, ValueError): return 0.0

        produtos = {}
        base_info = None
        cat_atual = ''
        last_row = ws.UsedRange.Row + ws.UsedRange.Rows.Count - 1

        for r in range(1, last_row + 1):
            row0 = r - 1
            cell_a = ws.Cells(r, 1).Value
            cell_b = ws.Cells(r, 2).Value

            if row0 == 1:
                base_info = str(cell_a or '').split('|')[0].replace('Base:', '').strip()
            if row0 < 4:
                continue
            if not cell_b:
                continue
            nome_str = str(cell_b).strip()
            if nome_str.startswith('  TOTAL') or nome_str.startswith('  '):
                continue
            if cell_a:
                cat_atual = str(cell_a).strip()

            # P=col16, Q=col17, R=col18 (COM 1-indexed) = TOTAL Sex, Seg, Qua
            sex = int(_v(ws.Cells(r, 16).Value))
            seg = int(_v(ws.Cells(r, 17).Value))
            qua = int(_v(ws.Cells(r, 18).Value))

            key = _norm_reg_name(nome_str)
            produtos[key] = {'nome': nome_str, 'cat': cat_atual,
                             'seg': seg, 'qua': qua, 'sex': sex}

        return produtos, base_info
    finally:
        if wb:
            wb.Close(SaveChanges=False)
        try: xl.Quit()
        except Exception: pass


def _ler_plano_via_openpyxl_fallback():
    """Fallback openpyxl — cache pode estar desatualizado para células de fórmula."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(CONSOLIDADO_PATH, read_only=True, data_only=True)
        ws = wb['Plano Prod. Sem Feriado']
    except Exception:
        return {}, None

    def _v(x):
        try: return float(x) if x is not None else 0.0
        except (TypeError, ValueError): return 0.0

    produtos = {}
    base_info = None
    cat_atual = ''

    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 1:
            base_info = str(row[0] or '').split('|')[0].replace('Base:', '').strip()
        if i < 4:
            continue
        nome = row[1]
        if not nome:
            continue
        nome_str = str(nome).strip()
        if nome_str.startswith('  TOTAL') or nome_str.startswith('  '):
            continue
        if row[0]:
            cat_atual = str(row[0]).strip()
        sex = int(_v(row[15]))
        seg = int(_v(row[16]))
        qua = int(_v(row[17]))
        key = _norm_reg_name(nome_str)
        produtos[key] = {'nome': nome_str, 'cat': cat_atual,
                         'seg': seg, 'qua': qua, 'sex': sex}
    return produtos, base_info

def _get_prev_items(db, reg_id):
    if not reg_id:
        return {}
    rows = db.execute(
        'SELECT produto, categoria, qtd_planejada FROM registro_itens WHERE registro_id=?',
        (reg_id,)).fetchall()
    result = {}
    for r in rows:
        key = _norm_reg_name(r['produto'])
        result[key] = {'cat': r['categoria'] or '', 'qtd': r['qtd_planejada'] or 0,
                       'nome_orig': (r['produto'] or '').upper().strip()}
    return result

@app.route('/previsao', methods=['GET','POST'])
def previsao():
    EXCLUIR = {'MIX DE FRUTAS UVA E MELAO 150G'}

    plano, base_info = _ler_plano_producao()

    produtos = []
    for key, v in sorted(plano.items(), key=lambda x: (x[1]['cat'], x[0])):
        if key in EXCLUIR:
            continue
        p = dict(v)
        p['key'] = key
        p['prev_total'] = v['seg'] + v['qua'] + v['sex']
        p['slug'] = str(abs(hash(key)))
        produtos.append(p)

    return render_template('previsao.html', produtos=produtos, base_info=base_info)


@app.route('/previsao/necessidade', methods=['POST'])
def previsao_necessidade():
    norm_name = _norm_reg_name
    ALIASES = {
        'CUSCUZ':                           16,
        'MIX DE FRUTAS UVA E MANGA':        12,
        'SALADA TERIYAKI COM PROTEINA':      4,
        'SANDUICHE DE PEITO DE PERU':       11,
        'GELATINA DE MORANGO':              17,
        'GELATINA DE UVA':                  18,
        'OVERNIGHT 180G':                   31,
    }

    db = get_db()
    prods_all = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    prod_map = {norm_name(p['nome']): p['id'] for p in prods_all}
    for alias_key, pid in ALIASES.items():
        prod_map[norm_name(alias_key)] = pid

    slugs = [k[3:] for k in request.form if k.startswith('qs_')]
    matched_dia = {}
    matched_sem = {}
    sem_ficha = []

    for slug in slugs:
        nome = request.form.get(f'nom_{slug}', '')
        try: qty_seg = float(request.form.get(f'qs_{slug}', 0) or 0)
        except Exception: qty_seg = 0
        try: qty_qua = float(request.form.get(f'qq_{slug}', 0) or 0)
        except Exception: qty_qua = 0
        try: qty_sex = float(request.form.get(f'qx_{slug}', 0) or 0)
        except Exception: qty_sex = 0

        pid = prod_map.get(norm_name(nome))
        if pid:
            if qty_seg > 0:
                matched_dia[pid] = matched_dia.get(pid, 0) + qty_seg
            if qty_qua + qty_sex > 0:
                matched_sem[pid] = matched_sem.get(pid, 0) + qty_qua + qty_sex
        elif qty_seg + qty_qua + qty_sex > 0:
            sem_ficha.append({'nome': nome, 'qty_dia': qty_seg, 'qty_sem': qty_qua + qty_sex})

    # Lista do próximo dia (vs estoque atual)
    form_dia = {f'qty_{p["id"]}': matched_dia.get(p['id'], 0) for p in prods_all}
    lista_dia, custo_dia = _calcular_lista(prods_all, form_dia)
    lista_dia = [i for i in lista_dia if i['qtd_necessaria'] > 0]

    # Projetar estoque após o dia 1 (após compras + consumo)
    all_estoques = {r['id']: float(r['estoque_atual'] or 0) + float(r['estoque_central'] or 0)
                    for r in db.execute('SELECT id, estoque_atual, estoque_central FROM insumos').fetchall()}
    db.close()

    estoque_pos_dia1 = dict(all_estoques)
    for item in lista_dia:
        iid = item['id']
        est = item['estoque_disponivel']
        uso = item['qtd_necessaria']
        compra_uso = item['qtd_compra'] * item['fator_conversao']
        # Após consumir para o dia 1 e receber compras: sobra = est - uso + compra_uso
        estoque_pos_dia1[iid] = max(0.0, est - uso + compra_uso)

    # Lista do restante da semana (vs estoque projetado após dia 1)
    form_sem = {f'qty_{p["id"]}': matched_sem.get(p['id'], 0) for p in prods_all}
    lista_sem, custo_sem = _calcular_lista(prods_all, form_sem, estoque_override=estoque_pos_dia1)
    lista_sem = [i for i in lista_sem if i['qtd_necessaria'] > 0]

    resultado = {
        'lista_dia': lista_dia,
        'custo_dia': custo_dia,
        'lista_sem': lista_sem,
        'custo_sem': custo_sem,
        'custo_total': custo_dia + custo_sem,
        'sem_ficha': sem_ficha,
        'falta_preco': any(i['preco_compra'] is None for i in lista_dia + lista_sem),
    }
    return render_template('previsao_necessidade.html', resultado=resultado)


@app.route('/previsao/lista', methods=['POST'])
def previsao_lista():
    norm_name = _norm_reg_name

    # Mapeamento manual: nome normalizado do registro → id do produto
    ALIASES = {
        'CUSCUZ':                           16,  # Cuscuz carne do sol 170 gr
        'MIX DE FRUTAS UVA E MANGA':        12,  # Mix frutas uva + manga
        'SALADA TERIYAKI COM PROTEINA':      4,  # Salada teriyaki
        'SANDUICHE DE PEITO DE PERU':       11,  # Sanduíche misto com peito de peru
        'GELATINA DE MORANGO':              17,  # Sobremesa gelatina morango
        'GELATINA DE UVA':                  18,  # Sobremesa gelatina uva
        'OVERNIGHT 180G':                   31,  # Overnight Frutas vermelhas
    }

    db = get_db()
    prods_all = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    prod_map = {norm_name(p['nome']): p['id'] for p in prods_all}
    # Injeta aliases no mapa
    for alias_key, pid in ALIASES.items():
        prod_map[norm_name(alias_key)] = pid

    # Coleta quantidades submetidas: nom_<slug> + qty_<slug>
    slugs = [k[4:] for k in request.form if k.startswith('nom_')]
    matched = {}   # pid -> qty
    sem_ficha = [] # sem correspondência

    for slug in slugs:
        nome = request.form.get(f'nom_{slug}', '')
        try:
            qty = float(request.form.get(f'qty_{slug}', 0) or 0)
        except Exception:
            qty = 0
        if qty <= 0:
            continue
        pid = prod_map.get(norm_name(nome))
        if pid:
            matched[pid] = matched.get(pid, 0) + qty
        else:
            sem_ficha.append({'nome': nome, 'qty': qty})

    form_calc = {f'qty_{p["id"]}': matched.get(p['id'], 0) for p in prods_all}
    lista, custo_total = _calcular_lista(prods_all, form_calc)
    db.close()

    lista_filtrada = [i for i in lista if i['qtd_necessaria'] > 0]
    sobra_total = sum(i['sobra_valor'] for i in lista_filtrada if i.get('sobra_valor') is not None)
    resultado = {
        'lista': lista_filtrada,
        'custo_total': custo_total,
        'sobra_total': sobra_total,
        'falta_preco': any(i['preco_compra'] is None for i in lista_filtrada),
        'sem_ficha': sem_ficha,
    }
    return render_template('previsao_lista.html', resultado=resultado)

# ── Registro de Produção ─────────────────────────────────────
# Corte entre registros antigos e o novo controle: 23/10/2026 00:00 de Brasília (criado_em é UTC)
REGISTRO_CORTE = '2026-10-23 03:00:00'

@app.route('/registros')
def registro_lista():
    db = get_db()
    regs = db.execute('''
        SELECT r.*, COUNT(i.id) as n_itens,
               SUM(CASE WHEN i.concluido=1 THEN 1 ELSE 0 END) as n_concluidos,
               COALESCE(SUM(i.qtd_planejada),0) as total_planejado
        FROM registros_producao r
        LEFT JOIN registro_itens i ON i.registro_id = r.id
        GROUP BY r.id ORDER BY r.data DESC, r.rodada
    ''').fetchall()
    db.close()
    from datetime import date as _date
    hoje = _date.today().isoformat()
    tab = request.args.get('tab', 'historico')
    reg_hist   = [r for r in regs if r['data'] <= hoje or r['no_historico']]
    reg_futura = [r for r in regs if r['data'] > hoje and not r['no_historico']]
    lista = reg_futura if tab == 'futura' else reg_hist
    novos  = [r for r in lista if (r['criado_em'] or '') >= REGISTRO_CORTE]
    # (âncora, título, ícone, cor do badge, registros)
    grupos = [
        ('pereciveis', 'Perecíveis', 'bi-basket', 'bg-primary',
         [r for r in novos if (r['tipo'] or 'pereciveis') == 'pereciveis']),
        ('pratos', 'Pratos', 'bi-egg-fried', 'bg-danger',
         [r for r in novos if r['tipo'] == 'pratos']),
        ('antigos', 'Lançados até 22/10/2026', 'bi-archive', 'bg-secondary',
         [r for r in lista if (r['criado_em'] or '') < REGISTRO_CORTE]),
    ]
    return render_template('registro_lista.html', registros=regs,
                           reg_hist=reg_hist, reg_futura=reg_futura, hoje=hoje, tab=tab,
                           grupos=grupos)

@app.route('/registros/<int:id>', methods=['GET', 'POST'])
def registro_ver(id):
    db = get_db()
    reg = db.execute('SELECT * FROM registros_producao WHERE id=?', (id,)).fetchone()
    if not reg:
        db.close(); return redirect(url_for('registro_lista'))
    itens = db.execute('''SELECT ri.*,
           COALESCE((SELECT SUM(d.qtd_descartada) FROM descartes d WHERE d.registro_item_id=ri.id),0) as total_descarte,
           (SELECT GROUP_CONCAT(d.local||':'||d.qtd_descartada,' / ') FROM descartes d WHERE d.registro_item_id=ri.id) as desc_pdv
        FROM registro_itens ri WHERE ri.registro_id=?
        ORDER BY ri.ordem, ri.categoria, ri.produto''', (id,)).fetchall()
    db.close()
    cats = {}
    for it in itens:
        cat = it['categoria'] or 'Outros'
        cats.setdefault(cat, []).append(it)
    n_concluidos = sum(1 for i in itens if i['concluido'])

    unmatched = []
    db = get_db()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    db.close()
    import unicodedata as _ud, re as _re2
    def norm(s):
        s = _ud.normalize('NFKD', s).encode('ascii','ignore').decode().lower().strip()
        return _re2.sub(r'\s+', ' ', s)
    form = {}
    for it in itens:
        qtd = it['qtd_planejada'] or 0
        if qtd <= 0:
            continue
        found = _match_produto_registro(it['produto'], prods)
        if found:
            form[f'qty_{found["id"]}'] = qtd
        else:
            unmatched.append(it['produto'])
    lista, custo_total = _calcular_lista(prods, form)
    resultado = {'lista': lista, 'custo_total': custo_total,
                 'falta_preco': any(i['preco_compra'] is None for i in lista)}

    # Descartes por item e PDV
    db = get_db()
    desc_rows = db.execute(
        '''SELECT d.registro_item_id, d.local, SUM(d.qtd_descartada) as qtd
           FROM descartes d
           JOIN registro_itens ri ON ri.id = d.registro_item_id
           WHERE ri.registro_id=?
           GROUP BY d.registro_item_id, d.local
           ORDER BY d.registro_item_id, d.local''', (id,)
    ).fetchall()
    db.close()
    desc_map = {}  # {item_id: {pdv: qty}}
    for d in desc_rows:
        desc_map.setdefault(d['registro_item_id'], {})[d['local']] = d['qtd']

    # Vendas por produto e dia
    db = get_db()
    vendas_rows = db.execute(
        'SELECT * FROM registro_vendas WHERE registro_id=? ORDER BY data, produto', (id,)
    ).fetchall()
    db.close()
    # vendas_map: {produto -> [{'data', 'ptg', 'amaro', 'izabel', 'agnus', 'total'}]}
    vendas_map = {}
    vendas_datas = []
    for v in vendas_rows:
        prod = v['produto']
        d = v['data']
        if d not in vendas_datas:
            vendas_datas.append(d)
        vendas_map.setdefault(prod, []).append({
            'data': d, 'ptg': v['ptg'] or 0, 'amaro': v['amaro'] or 0,
            'izabel': v['izabel'] or 0, 'agnus': v['agnus'] or 0,
            'total': (v['ptg'] or 0) + (v['amaro'] or 0) + (v['izabel'] or 0) + (v['agnus'] or 0)
        })

    return render_template('registro_ver.html', reg=reg, itens=itens, cats=cats,
                           n_concluidos=n_concluidos, total_itens=len(itens),
                           resultado=resultado, unmatched=unmatched,
                           vendas_map=vendas_map, vendas_datas=vendas_datas,
                           desc_map=desc_map)

@app.route('/registros/<int:id>/exportar', methods=['GET'])
def registro_exportar(id):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        flash('openpyxl não instalado.', 'danger')
        return redirect(url_for('registro_ver', id=id))

    db = get_db()
    reg = db.execute('SELECT * FROM registros_producao WHERE id=?', (id,)).fetchone()
    itens = db.execute('SELECT * FROM registro_itens WHERE registro_id=? ORDER BY ordem, categoria, produto', (id,)).fetchall()
    prods = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    db.close()

    import unicodedata, re as _re
    def norm(s):
        s = unicodedata.normalize('NFKD', s).encode('ascii','ignore').decode().lower().strip()
        return _re.sub(r'\s+', ' ', s)
    form = {}
    for it in itens:
        qtd = it['qtd_planejada'] or 0
        if qtd <= 0: continue
        found = _match_produto_registro(it['produto'], prods)
        if found:
            form[f'qty_{found["id"]}'] = qtd
    lista, custo_total = _calcular_lista(prods, form)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Lista de Compras'
    verde_escuro = '375623'
    verde_claro  = 'E8F5E9'
    cinza_header = '1A3A5C'
    branco       = 'FFFFFF'
    def cell_fill(c): return PatternFill('solid', fgColor=c)
    def border_thin():
        s = Side(style='thin', color='CCCCCC')
        return Border(left=s, right=s, top=s, bottom=s)

    data_reg = reg['data'][8:10] + '/' + reg['data'][5:7] + '/' + reg['data'][0:4]
    ws.merge_cells('A1:K1')
    ws['A1'] = f'Lista de Compras — Registro {data_reg} (Rodada {reg["rodada"]})'
    ws['A1'].font = Font(bold=True, size=14, color=branco)
    ws['A1'].fill = cell_fill(cinza_header)
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 28
    ws.merge_cells('A2:K2')
    ws['A2'] = f'Gerado em {datetime.now().strftime("%d/%m/%Y %H:%M")}'
    ws['A2'].font = Font(italic=True, size=10, color='666666')
    ws['A2'].alignment = Alignment(horizontal='center')
    ws.row_dimensions[2].height = 16

    headers = ['#', 'Insumo', 'Fornecedor', 'Conteúdo/Emb.', 'Qtd. Necessária', 'Unid. Uso',
               'Em Estoque', 'Qtd. a Comprar', 'Unid. Compra', 'Preço / Unid. (R$)', 'Valor Previsto (R$)']
    for col, h in enumerate(headers, 1):
        c = ws.cell(row=4, column=col, value=h)
        c.font = Font(bold=True, color=branco, size=10)
        c.fill = cell_fill(verde_escuro)
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = border_thin()
    ws.row_dimensions[4].height = 32

    for i, item in enumerate(lista, 1):
        row = i + 4
        fill = cell_fill(verde_claro) if i % 2 == 0 else cell_fill(branco)
        if item['qtd_compra'] == 0: fill = cell_fill('F1F8E9')
        vals = [i, item['nome'], item.get('fornecedor') or '—',
                item.get('pkg_info') or '—',
                round(item['qtd_necessaria'], 2), item['unidade_uso'],
                round(item['estoque_disponivel'], 2) if item['estoque_disponivel'] else '—',
                item['qtd_compra'] if item['qtd_compra'] > 0 else 'Coberto',
                item['unidade_compra'],
                item['preco_compra'] if item['preco_compra'] else '—',
                round(item['valor'], 2) if item['preco_compra'] and item['qtd_compra'] > 0 else '—']
        aligns = ['center','left','left','left','right','center','right','right','center','right','right']
        for col, (val, aln) in enumerate(zip(vals, aligns), 1):
            c = ws.cell(row=row, column=col, value=val)
            c.fill = fill
            c.alignment = Alignment(horizontal=aln, vertical='center')
            c.border = border_thin()
            c.font = Font(size=10)
            if col in (5, 7, 8) and isinstance(val, (int, float)): c.number_format = '#,##0.00'
            if col in (10, 11) and isinstance(val, float): c.number_format = 'R$ #,##0.0000'

    total_row = len(lista) + 5
    ws.merge_cells(f'A{total_row}:J{total_row}')
    ws[f'A{total_row}'] = 'VALOR TOTAL PREVISTO DE COMPRAS'
    ws[f'A{total_row}'].font = Font(bold=True, color=branco, size=11)
    ws[f'A{total_row}'].fill = cell_fill(verde_escuro)
    ws[f'A{total_row}'].alignment = Alignment(horizontal='right', vertical='center')
    ws[f'K{total_row}'] = round(custo_total, 2)
    ws[f'K{total_row}'].font = Font(bold=True, color=branco, size=11)
    ws[f'K{total_row}'].fill = cell_fill(verde_escuro)
    ws[f'K{total_row}'].alignment = Alignment(horizontal='right', vertical='center')
    ws[f'K{total_row}'].number_format = 'R$ #,##0.00'
    ws.row_dimensions[total_row].height = 24
    widths = [5, 36, 20, 18, 16, 12, 14, 16, 14, 20, 20]
    for col, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(col)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f'lista_compras_{data_reg.replace("/","_")}.xlsx'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/registros/<int:id>/item/<int:item_id>/salvar', methods=['POST'])
def registro_item_salvar(id, item_id):
    d = request.json or {}
    qtd = d.get('qtd_produzida')
    concluido = int(d.get('concluido', 0))
    obs = d.get('observacao', '')
    lote = d.get('lote', '')
    qtd_val = float(qtd) if str(qtd).strip() not in ('', 'null', 'None') else None
    def _int(v): return int(v) if str(v).strip() not in ('', 'null', 'None') else None
    port  = _int(d.get('qtd_portugues'))
    amaro = _int(d.get('qtd_amaro'))
    izabel= _int(d.get('qtd_izabel'))
    agnus = _int(d.get('qtd_agnus'))
    cris  = _int(d.get('qtd_cris'))
    kits  = _int(d.get('qtd_agnus_kits'))
    amaro2= _int(d.get('qtd_amaro2'))
    bahia = _int(d.get('qtd_bahia'))
    central = _int(d.get('qtd_central'))
    env_port  = _int(d.get('env_portugues'))
    env_amaro = _int(d.get('env_amaro'))
    env_izabel= _int(d.get('env_izabel'))
    env_agnus = _int(d.get('env_agnus'))
    env_cris  = _int(d.get('env_cris'))
    env_kits  = _int(d.get('env_agnus_kits'))
    env_amaro2= _int(d.get('env_amaro2'))
    env_bahia = _int(d.get('env_bahia'))
    env_central = _int(d.get('env_central'))
    db = get_db()
    db.execute('''UPDATE registro_itens
                  SET qtd_produzida=?, concluido=?, observacao=?, lote=?,
                      qtd_portugues=?, qtd_amaro=?, qtd_izabel=?, qtd_agnus=?, qtd_cris=?,
                      qtd_agnus_kits=?, qtd_amaro2=?, qtd_bahia=?, qtd_central=?,
                      env_portugues=?, env_amaro=?, env_izabel=?, env_agnus=?, env_cris=?,
                      env_agnus_kits=?, env_amaro2=?, env_bahia=?, env_central=?
                  WHERE id=? AND registro_id=?''',
               (qtd_val, concluido, obs, lote or None,
                port, amaro, izabel, agnus, cris,
                kits, amaro2, bahia, central,
                env_port, env_amaro, env_izabel, env_agnus, env_cris,
                env_kits, env_amaro2, env_bahia, env_central, item_id, id))
    soma_pdv = sum(v or 0 for v in (port, amaro, izabel, agnus, cris, kits, amaro2, bahia, central))
    if soma_pdv > 0:
        db.execute('UPDATE registro_itens SET qtd_planejada=? WHERE id=? AND registro_id=?',
                   (soma_pdv, item_id, id))
    db.commit()
    # Auto-atualizar status do registro se todos concluídos
    total = db.execute('SELECT COUNT(*) FROM registro_itens WHERE registro_id=?', (id,)).fetchone()[0]
    feitos = db.execute('SELECT COUNT(*) FROM registro_itens WHERE registro_id=? AND concluido=1', (id,)).fetchone()[0]
    if feitos > 0 and feitos < total:
        db.execute("UPDATE registros_producao SET status='em_producao' WHERE id=? AND status='planejado'", (id,))
    elif feitos == total and total > 0:
        db.execute("UPDATE registros_producao SET status='concluido' WHERE id=?", (id,))
    db.commit(); db.close()
    return jsonify(ok=True, n_concluidos=feitos, total=total)


def _reserva_estoque(db, prods_all, prod_map, ids, primeira_data):
    """Produções programadas entre amanhã e a véspera do primeiro dia da lista,
    ainda não concluídas: o consumo delas fica reservado no estoque."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    hoje = _dt.now(_tz(_td(hours=-3))).date().isoformat()
    ph = ','.join('?' * len(ids))
    regs = db.execute(
        f'''SELECT id, rodada, data FROM registros_producao
            WHERE data > ? AND data < ? AND COALESCE(status, '') <> 'concluido'
              AND id NOT IN ({ph}) ORDER BY data''',
        [hoje, primeira_data, *ids]).fetchall()
    form = {}
    for reg in regs:
        for it in db.execute('SELECT produto, qtd_planejada FROM registro_itens WHERE registro_id=?',
                             (reg['id'],)).fetchall():
            pid = prod_map.get(_norm_reg_name(it['produto']))
            qty = float(it['qtd_planejada'] or 0)
            if pid and qty > 0:
                form[f'qty_{pid}'] = form.get(f'qty_{pid}', 0) + qty
    if not form:
        return regs, {}
    lista, _ = _calcular_lista(prods_all, form, estoque_override={})
    return regs, {i['id']: i['qtd_necessaria'] for i in lista}


def _estoques_com_reserva(db, reservado):
    """Devolve (estoque físico, estoque disponível depois da reserva) por insumo."""
    fisico = {r['id']: float(r['estoque_atual'] or 0) + float(r['estoque_central'] or 0)
              for r in db.execute('SELECT id, estoque_atual, estoque_central FROM insumos').fetchall()}
    disponivel = {iid: max(0.0, est - reservado.get(iid, 0.0)) for iid, est in fisico.items()}
    return fisico, disponivel


@app.route('/registros/lista-compras', methods=['POST'])
def registros_lista_compras():
    ids = request.form.getlist('reg_ids')
    if not ids:
        flash('Selecione ao menos um registro.', 'warning')
        return redirect(url_for('registro_lista', tab='futura'))

    ALIASES = {
        'CUSCUZ':                                16,
        'CUSCUZ CARNE SOL':                      16,
        'MIX DE FRUTAS UVA E MANGA':             12,
        'SALADA TERIYAKI COM PROTEINA':           4,
        'SANDUICHE DE PEITO DE PERU':            11,
        'GELATINA DE MORANGO':                   17,
        'GELATINA DE UVA':                       18,
        'OVERNIGHT 180G':                        31,
        'OVERNIGHT 180g':                        31,
        'SALADA PEITO DE FRANGO + PROTEINA':     24,
        'MANDIOQUINHA ROSBIFE':                   7,
    }

    db = get_db()
    prods_all = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    prod_map = {_norm_reg_name(p['nome']): p['id'] for p in prods_all}
    for n_prato, pid in list(prod_map.items()):
        if n_prato.startswith('PRATO '):   # o plano escreve os pratos sem "Prato"
            prod_map.setdefault(n_prato[6:].strip(), pid)
    for alias_key, pid in ALIASES.items():
        prod_map[_norm_reg_name(alias_key)] = pid

    # Busca itens dos registros selecionados
    placeholders = ','.join('?' * len(ids))
    itens = db.execute(
        f'''SELECT ri.produto, SUM(ri.qtd_planejada) as total,
                   GROUP_CONCAT(DISTINCT rp.rodada) as rodadas
            FROM registro_itens ri
            JOIN registros_producao rp ON rp.id = ri.registro_id
            WHERE ri.registro_id IN ({placeholders})
            GROUP BY ri.produto''',
        ids
    ).fetchall()

    registros_sel = db.execute(
        f'SELECT rodada, data FROM registros_producao WHERE id IN ({placeholders}) ORDER BY data',
        ids
    ).fetchall()
    regs_reserva, reservado = _reserva_estoque(db, prods_all, prod_map, ids,
                                               registros_sel[0]['data'])
    estoque_fisico, estoque_disp = _estoques_com_reserva(db, reservado)
    db.close()

    matched = {}
    sem_ficha = []
    for it in itens:
        nome = (it['produto'] or '').strip().upper()
        total = float(it['total'] or 0)
        if total <= 0:
            continue
        pid = prod_map.get(_norm_reg_name(nome))
        if pid:
            matched[pid] = matched.get(pid, 0) + total
        else:
            sem_ficha.append({'nome': nome, 'qty': total})

    form_data = {f'qty_{pid}': qty for pid, qty in matched.items()}
    lista, custo_total = _calcular_lista(prods_all, form_data, estoque_override=estoque_disp)
    lista = [i for i in lista if i['qtd_necessaria'] > 0]
    for i in lista:
        i['estoque_fisico'] = estoque_fisico.get(i['id'], 0.0)
        i['reservado'] = reservado.get(i['id'], 0.0)

    return render_template('registros_lista_compras.html',
                           lista=lista, custo_total=custo_total,
                           regs_reserva=regs_reserva, n_reservados=len(reservado),
                           sem_ficha=sem_ficha, registros_sel=registros_sel,
                           reg_ids=ids)


# Peso médio (g por unidade) de frutas, verduras e legumes comprados por kg.
# Chave = trecho do nome do insumo (sem acento, minúsculo). Ajuste à vontade.
PESO_MEDIO_UNIDADE_G = {
    'cenoura': 120, 'tomate salada': 150, 'cebola': 150, 'beterraba': 150,
    'pepino': 250, 'pimentao': 200, 'repolho': 1500, 'batata bolinha': 60,
    'batata inglesa': 150, 'chuchu': 250, 'banana prata': 100, 'banana terra': 250,
    'abacate': 600, 'manga': 450, 'kiwi': 80, 'tangerina': 130, 'alho import': 50,
}


def _compra_arredondada(item):
    """Texto da compra em unidade fechada: pacote/kg arredondado p/ cima; hortifruti em unidades."""
    import unicodedata
    qc = item.get('qtd_compra') or 0
    if qc <= 0:
        return '—'
    uc = (item.get('unidade_compra') or item.get('unidade_uso') or '').strip()
    cat = unicodedata.normalize('NFKD', (item.get('categoria') or '')).encode('ascii', 'ignore').decode().lower()
    nome = unicodedata.normalize('NFKD', (item.get('nome') or '')).encode('ascii', 'ignore').decode().lower()
    hort = any(k in cat for k in ('fruta', 'verdura', 'legume')) or nome.startswith('hf.')
    if hort and uc.lower() == 'kg':
        for chave, peso in PESO_MEDIO_UNIDADE_G.items():
            if chave in nome:
                return f'{math.ceil(qc * 1000 / peso - 1e-9)} un (~{peso} g cada)'
    return f'{math.ceil(qc - 1e-9)} {uc}'.strip()


@app.route('/registros/lista-compras/exportar', methods=['POST'])
def registros_lista_compras_exportar():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from datetime import date as _date

    ids = request.form.getlist('reg_ids')
    if not ids:
        flash('Nenhum registro selecionado.', 'warning')
        return redirect(url_for('registro_lista', tab='futura'))

    ALIASES = {
        'CUSCUZ':                                16,
        'CUSCUZ CARNE SOL':                      16,
        'MIX DE FRUTAS UVA E MANGA':             12,
        'SALADA TERIYAKI COM PROTEINA':           4,
        'SANDUICHE DE PEITO DE PERU':            11,
        'GELATINA DE MORANGO':                   17,
        'GELATINA DE UVA':                       18,
        'OVERNIGHT 180G':                        31,
        'OVERNIGHT 180g':                        31,
        'SALADA PEITO DE FRANGO + PROTEINA':     24,
        'MANDIOQUINHA ROSBIFE':                   7,
    }

    db = get_db()
    prods_all = db.execute('SELECT * FROM produtos ORDER BY nome').fetchall()
    prod_map = {_norm_reg_name(p['nome']): p['id'] for p in prods_all}
    for n_prato, pid in list(prod_map.items()):
        if n_prato.startswith('PRATO '):   # o plano escreve os pratos sem "Prato"
            prod_map.setdefault(n_prato[6:].strip(), pid)
    for alias_key, pid in ALIASES.items():
        prod_map[_norm_reg_name(alias_key)] = pid

    placeholders = ','.join('?' * len(ids))
    registros_sel = db.execute(
        f'SELECT id, rodada, data FROM registros_producao WHERE id IN ({placeholders}) ORDER BY data', ids
    ).fetchall()

    # ── Monta matched (produto_id → qtd) por registro ──
    def _matched_para_reg(reg_id):
        itens = db.execute(
            'SELECT produto, qtd_planejada FROM registro_itens WHERE registro_id=?', (reg_id,)
        ).fetchall()
        matched = {}
        for it in itens:
            nome = (it['produto'] or '').strip().upper()
            qty = float(it['qtd_planejada'] or 0)
            if qty <= 0: continue
            pid = prod_map.get(_norm_reg_name(nome))
            if pid:
                matched[pid] = matched.get(pid, 0) + qty
        return matched

    regs_reserva, reservado = _reserva_estoque(db, prods_all, prod_map, ids,
                                               registros_sel[0]['data'])
    estoque_fisico, all_estoques = _estoques_com_reserva(db, reservado)

    # ── Cascata: cada dia herda o estoque projetado do anterior ──
    estoque_proj = dict(all_estoques)
    dias_ins = []
    for reg in registros_sel:
        matched = _matched_para_reg(reg['id'])
        form_data = {f'qty_{pid}': qty for pid, qty in matched.items()}

        # Cascata: usa estoque projetado do dia anterior
        lista, custo = _calcular_lista(prods_all, form_data, estoque_override=estoque_proj)
        lista = [i for i in lista if i['qtd_necessaria'] > 0]

        # Independente (sem cascata): sempre usa estoque original
        lista_ind, custo_ind = _calcular_lista(prods_all, form_data,
                                               estoque_override=dict(all_estoques))
        lista_ind = [i for i in lista_ind if i['qtd_necessaria'] > 0]
        ind_map = {i['id']: i for i in lista_ind}

        # Projeta estoque após este dia
        for item in lista:
            iid = item['id']
            est = estoque_proj.get(iid, 0.0)
            uso = item['qtd_necessaria']
            compra_uso = item['qtd_compra'] * item['fator_conversao']
            estoque_proj[iid] = max(0.0, est - uso + compra_uso)

        dias_ins.append({'reg': reg, 'lista': lista, 'custo': custo,
                         'lista_ind': lista_ind, 'custo_ind': custo_ind,
                         'ind_map': ind_map})

    db.close()

    # Índice unificado de insumos para o Consolidado
    union_ins = {}
    for d in dias_ins:
        for item in d['lista']:
            union_ins[item['id']] = item
    todos_insumos = sorted(union_ins.items(), key=lambda x: x[1]['nome'])

    # ── Estilos ───────────────────────────────────────
    AZUL = '1A3A5C'; VERDE = '1E6B3C'; BRANCO = 'FFFFFF'
    AMBAR = 'FFF3E0'; CINZA = 'F4F6F9'; AZUL_CL = 'E9F0FA'
    CORES_DIA = ['2E75B6', '2E8B57', 'B85C00', '6B3FA0', '8B0000']

    def fill(h): return PatternFill('solid', fgColor=h)
    def font(bold=False, color='000000', sz=9): return Font(bold=bold, color=color, size=sz)
    def aln(h='center', v='center'): return Alignment(horizontal=h, vertical=v)
    thin = Side(style='thin', color='CCCCCC')
    brd = Border(left=thin, right=thin, top=thin, bottom=thin)

    wb = Workbook()
    wb.remove(wb.active)  # remove aba vazia

    def _fmt_brl(v): return f"R$ {v:,.2f}".replace(',','X').replace('.',',').replace('X','.')
    def _fmt_qc(qc): return (int(qc) if qc == int(qc) else qc) if qc > 0 else '—'

    # ── Aba por dia (lista já calculada em cascata) ───────────────────────────
    for di, d in enumerate(dias_ins):
        reg = d['reg']
        lista = d['lista']
        custo_dia = d['custo']
        cor = CORES_DIA[di % len(CORES_DIA)]
        label = reg['rodada']
        safe_title = label.replace('/', '-')[:31]
        ws = wb.create_sheet(title=safe_title)

        # 10 colunas: #, Insumo, Cat 1, Necessário, Est.Cascata, Compra Cascata, Compra Indep, Unid, Preço, Valor
        ws.merge_cells('A1:L1')
        ws['A1'] = f'Produção — {label}  (dia {di+1} de {len(dias_ins)})'
        ws['A1'].font = Font(bold=True, color=BRANCO, size=11)
        ws['A1'].fill = fill(cor); ws['A1'].alignment = aln()
        ws.row_dimensions[1].height = 20

        hdrs = ['#', 'Insumo', 'Cat 1', 'Qtd Necessária', 'Estoque (cascata)',
                'Compra Cascata', 'Compra Indep.', 'Unid.', 'Preço/Unid.', 'Valor (R$)',
                'Compra arredondada\n(cascata)', 'Compra arredondada\n(indep.)']
        cor_ind = 'B8520A'  # laranja para col indep
        ws.row_dimensions[2].height = 28
        for ci, h in enumerate(hdrs, 1):
            c = ws.cell(row=2, column=ci, value=h)
            c.font = Font(bold=True, color=BRANCO, size=9)
            c.fill = fill(cor if ci != 7 else 'C0612B')
            c.alignment = aln(); c.border = brd

        ws.column_dimensions['A'].width = 5
        ws.column_dimensions['B'].width = 34
        from openpyxl.utils import get_column_letter
        widths = [13, 15, 16, 14, 14, 10, 12, 12, 24, 24]
        for i, w in enumerate(widths):
            ws.column_dimensions[get_column_letter(3 + i)].width = w

        ind_map = d['ind_map']
        row = 3
        for idx, item in enumerate(sorted(lista, key=lambda x: x['nome']), 1):
            qc   = item['qtd_compra']
            ind  = ind_map.get(item['id'])
            qc_i = ind['qtd_compra'] if ind else 0
            preco = item.get('preco_compra')
            valor = item.get('valor')
            bg   = AMBAR if (qc > 0 or qc_i > 0) else CINZA
            est  = item['estoque_disponivel']
            vals = [
                idx,
                item['nome'],
                item.get('cat1') or '—',
                f"{item['qtd_necessaria']:.0f} {item['unidade_uso']}",
                f"{est:.0f}" if est > 0 else '—',
                _fmt_qc(qc),
                _fmt_qc(qc_i),
                item.get('unidade_compra') or item['unidade_uso'],
                _fmt_brl(preco) if preco else '—',
                _fmt_brl(valor) if valor else '—',
                _compra_arredondada(item),
                _compra_arredondada({**item, 'qtd_compra': qc_i}),
            ]
            for ci, val in enumerate(vals, 1):
                c = ws.cell(row=row, column=ci, value=val)
                c.fill = fill(bg); c.border = brd
                c.alignment = aln() if ci != 2 else aln('left')
                if ci == 11:
                    c.font = font(bold=(qc > 0), color='1E6B3C')
                elif ci == 12:
                    c.font = font(bold=(qc_i > 0), color=cor_ind if qc_i > 0 else '000000')
                elif ci == 6:
                    c.font = font(bold=(qc > 0), color='CC2200' if qc > 0 else '000000')
                elif ci == 7:
                    c.font = font(bold=(qc_i > 0), color=cor_ind if qc_i > 0 else '000000')
                else:
                    c.font = font()
            row += 1

        # Total financeiro da aba — cascata + indep
        custo_ind = d['custo_ind']
        ws.merge_cells(f'A{row}:E{row}')
        c = ws.cell(row=row, column=1, value='TOTAL ESTIMADO')
        c.font = Font(bold=True, color=BRANCO, size=10)
        c.fill = fill(cor); c.alignment = aln('right')
        # cascata
        c = ws.cell(row=row, column=6, value=_fmt_brl(custo_dia))
        c.font = Font(bold=True, color='FFD700', size=10)
        c.fill = fill(cor); c.alignment = aln()
        # indep
        c = ws.cell(row=row, column=7, value=_fmt_brl(custo_ind))
        c.font = Font(bold=True, color='FFD700', size=10)
        c.fill = fill('C0612B'); c.alignment = aln()
        ws.merge_cells(f'H{row}:J{row}')
        c = ws.cell(row=row, column=8, value='← cascata  |  indep. →')
        c.font = Font(italic=True, color='888888', size=8)
        c.fill = fill(CINZA); c.alignment = aln()

    # ── Aba consolidada ───────────────────────────────
    n_dias = len(dias_ins)
    ws = wb.create_sheet(title='Consolidado')
    from openpyxl.utils import get_column_letter

    # Monta mapa por dia para lookup rápido: {di: {iid: item}}
    dia_maps = [{item['id']: item for item in d['lista']} for d in dias_ins]

    # Colunas: #, Insumo, Cat 1, Unid. | [dia qtd_nec x n] | Total Nec | Est. Atual | Compra Cascata | Unid.Compra | Preço | Valor
    n_cols = 4 + n_dias + 8
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols)
    ws.cell(1, 1).value = f'Lista de Compras Consolidada — {_date.today().strftime("%d/%m/%Y")}'
    if regs_reserva:
        ws.cell(1, 1).value += '  |  Estoque reservado para: ' + ', '.join(r['rodada'] for r in regs_reserva)
    ws.cell(1, 1).font = Font(bold=True, color=BRANCO, size=13)
    ws.cell(1, 1).fill = fill(AZUL); ws.cell(1, 1).alignment = aln()
    ws.row_dimensions[1].height = 22

    hdrs2 = ['#', 'Insumo', 'Cat 1', 'Unid.']
    for d in dias_ins:
        hdrs2.append(d['reg']['rodada'].split()[0][:10])
    hdrs2 += ['Total Nec.', 'Estoque', 'Reservado', 'A Comprar\n(cascata)', 'Unid.Compra', 'Preço/Un.', 'Valor (R$)',
              'Compra arredondada\n(un. fechada)']
    for ci, h in enumerate(hdrs2, 1):
        c = ws.cell(row=2, column=ci, value=h)
        c.font = Font(bold=True, color=BRANCO, size=9)
        c.fill = fill(VERDE); c.alignment = aln(); c.border = brd
    ws.row_dimensions[2].height = 28

    ws.column_dimensions['A'].width = 5
    ws.column_dimensions['B'].width = 36
    ws.column_dimensions['C'].width = 13
    ws.column_dimensions['D'].width = 8
    for ci in range(5, 5 + n_dias):
        ws.column_dimensions[get_column_letter(ci)].width = 11
    col_tot  = 5 + n_dias      # Total Nec.
    col_est  = col_tot + 1     # Estoque
    col_res  = col_est + 1     # Reservado
    col_comp = col_res + 1     # A Comprar
    col_uc   = col_comp + 1    # Unid.Compra
    col_prec = col_uc + 1      # Preço
    col_val  = col_prec + 1    # Valor
    for ci in range(col_tot, col_val + 1):
        ws.column_dimensions[get_column_letter(ci)].width = 13
    ws.column_dimensions[get_column_letter(col_val + 1)].width = 24

    custo_total = 0.0
    row = 3
    for idx, (iid, info) in enumerate(todos_insumos, 1):
        nome = info['nome']
        unid_uso = info['unidade_uso']
        uc = info.get('unidade_compra') or unid_uso
        preco = info.get('preco_compra')
        fator = info.get('fator_conversao', 1) or 1
        estoque = estoque_fisico.get(iid, 0.0)
        reserva = reservado.get(iid, 0.0)

        qtd_por_dia = [dia_maps[di].get(iid, {}).get('qtd_necessaria', 0) for di in range(n_dias)]
        qtd_total = sum(qtd_por_dia)
        # Compra cascata total = soma de qtd_compra de cada dia (já considera crédito do dia anterior)
        qc_casc = sum(dia_maps[di].get(iid, {}).get('qtd_compra', 0) for di in range(n_dias))
        valor = (qc_casc * preco) if (preco is not None and qc_casc > 0) else None
        if valor: custo_total += valor
        bg = AMBAR if qc_casc > 0 else CINZA

        row_vals = [idx, nome, info.get('cat1') or '—', unid_uso]
        for qtd_d in qtd_por_dia:
            row_vals.append(round(qtd_d, 1) if qtd_d > 0 else '—')
        row_vals += [
            round(qtd_total, 1),
            round(estoque, 1) if estoque > 0 else '—',
            round(reserva, 1) if reserva > 0 else '—',
            _fmt_qc(qc_casc),
            uc,
            _fmt_brl(preco) if preco else '—',
            _fmt_brl(valor) if valor else '—',
            _compra_arredondada({**info, 'qtd_compra': qc_casc}),
        ]
        for ci, val in enumerate(row_vals, 1):
            c = ws.cell(row=row, column=ci, value=val)
            c.fill = fill(bg); c.border = brd
            c.alignment = aln() if ci != 2 else aln('left')
            is_compra = ci == col_comp
            c.font = Font(size=9, bold=(is_compra and qc_casc > 0),
                          color='CC2200' if (is_compra and qc_casc > 0) else '000000')
        row += 1

    # Linha de totais por dia (custo indep. vs cascata)
    row += 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.cell(row, 1).value = 'Custo por dia (cascata)'
    ws.cell(row, 1).font = Font(bold=True, size=9, color=BRANCO)
    ws.cell(row, 1).fill = fill(AZUL); ws.cell(row, 1).alignment = aln('right')
    for di, d in enumerate(dias_ins):
        c = ws.cell(row=row, column=5 + di, value=_fmt_brl(d['custo']))
        c.font = Font(bold=True, color='FFD700', size=9)
        c.fill = fill(AZUL); c.alignment = aln()

    row += 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.cell(row, 1).value = 'Custo por dia (indep., sem cascata)'
    ws.cell(row, 1).font = Font(bold=True, size=9, color=BRANCO)
    ws.cell(row, 1).fill = fill('C0612B'); ws.cell(row, 1).alignment = aln('right')
    for di, d in enumerate(dias_ins):
        c = ws.cell(row=row, column=5 + di, value=_fmt_brl(d['custo_ind']))
        c.font = Font(bold=True, color='FFD700', size=9)
        c.fill = fill('C0612B'); c.alignment = aln()

    # Total geral cascata
    row += 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=col_val - 1)
    c = ws.cell(row=row, column=1, value='TOTAL GERAL (cascata)')
    c.font = Font(bold=True, color=BRANCO, size=10)
    c.fill = fill(AZUL); c.alignment = aln('right')
    c = ws.cell(row=row, column=col_val, value=_fmt_brl(custo_total))
    c.font = Font(bold=True, color='FFD700', size=10)
    c.fill = fill(AZUL); c.alignment = aln()

    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
    wb.save(tmp.name); tmp.close()
    fname = f'lista_compras_{_date.today().isoformat()}.xlsx'
    return send_file(tmp.name, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/registros/<int:id>/arquivar', methods=['POST'])
def registro_arquivar(id):
    db = get_db()
    db.execute('UPDATE registros_producao SET no_historico=1 WHERE id=?', (id,))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/registros/<int:id>/excluir', methods=['POST'])
def registro_excluir(id):
    db = get_db()
    db.execute('DELETE FROM registros_producao WHERE id=?', (id,))
    db.commit(); db.close()
    return jsonify(ok=True)

@app.route('/registros/<int:id>/lote', methods=['POST'])
def registro_lote(id):
    lote = (request.json or {}).get('lote', '')
    db = get_db()
    db.execute('UPDATE registros_producao SET lote=? WHERE id=?', (lote or None, id))
    db.commit()
    db.close()
    return jsonify(ok=True)


@app.route('/registros/<int:id>/status', methods=['POST'])
def registro_status(id):
    status = request.form.get('status', '')
    obs = request.form.get('observacoes', '')
    db = get_db()
    db.execute('UPDATE registros_producao SET status=?, observacoes=? WHERE id=?', (status, obs, id))
    db.commit(); db.close()
    return redirect(url_for('registro_ver', id=id))

# ── CAFÉ ──────────────────────────────────────────────────────────────
NESTLE_BEBIDAS = [
    ('expresso',        'Expresso'),
    ('curto',           'Curto'),
    ('duplo',           'Duplo'),
    ('americano',       'Americano'),
    ('capuccino',       'Capuccino'),
    ('cafe_leite',      'Café c/ Leite'),
    ('cafe_leite_curto','Café c/L Curto'),
    ('achoc_kitkat',    'Achoc. KitKat'),
    ('capp_alpino',     'Capp. Alpino'),
    ('achoc_alpino',    'Achoc. Alpino'),
    ('mocaccino_2f',    'Mocaccino 2F'),
    ('achoc_2f',        'Achoc. 2F'),
]
BBC_BEBIDAS = [
    ('bbc_cafe_longo',   'Café Longo'),
    ('bbc_cafe_curto',   'Café Curto'),
    ('bbc_cafe_pingado', 'Café Pingado'),
    ('bbc_capuccino',    'Capuccino'),
    ('bbc_mocaccino',    'Mocaccino'),
    ('bbc_chocolate',    'Chocolate'),
    ('bbc_choc_leite',   'Choc. c/ Leite'),
    ('bbc_leite',        'Leite'),
    ('bbc_chap_canela',  'Chap. c/ Canela'),
]

def _calc_delta(rows, col):
    """Calcula delta (consumo diário) como diferença entre leituras consecutivas."""
    deltas = []
    prev = None
    for r in rows:
        v = r[col]
        if v is not None and prev is not None:
            d = v - prev
            deltas.append(d if d >= 0 else None)
        else:
            deltas.append(None)
        prev = v if v is not None else prev
    return deltas

CAFE_FICHA_INSUMOS = [
    {'nome': 'Café em Grãos',   'unid': 'PCT', 'tam_kg': 1.0,  'pct_cx': 1, 'rs_cx': 126.83},
    {'nome': 'Cappuccino (pó)', 'unid': 'PCT', 'tam_kg': 1.3,  'pct_cx': 1, 'rs_cx': 127.56},
    {'nome': 'Alpino',           'unid': 'PCT', 'tam_kg': 1.3,  'pct_cx': 1, 'rs_cx': 226.41},
    {'nome': 'Kit Kat',          'unid': 'PCT', 'tam_kg': 1.3,  'pct_cx': 1, 'rs_cx': 226.41},
    {'nome': 'Dois Frades',      'unid': 'PCT', 'tam_kg': 1.3,  'pct_cx': 1, 'rs_cx': 212.29},
    {'nome': 'Nescafé Alegria',  'unid': 'PCT', 'tam_kg': 1.3,  'pct_cx': 6, 'rs_cx': 640.32},
]

CAFE_FICHA_COMPOSICAO = [
    {'col': 'expresso',        'produto': 'Expresso',       'insumos': [{'nome': 'Café em Grãos',   'gram': 7.0,  'doses_pct': 142}]},
    {'col': 'curto',           'produto': 'Curto',          'insumos': [{'nome': 'Café em Grãos',   'gram': 7.0,  'doses_pct': 142}]},
    {'col': 'duplo',           'produto': 'Duplo',          'insumos': [{'nome': 'Café em Grãos',   'gram': 10.0, 'doses_pct': 100}]},
    {'col': 'americano',       'produto': 'Americano',      'insumos': [{'nome': 'Café em Grãos',   'gram': 7.0,  'doses_pct': 142}]},
    {'col': 'capuccino',       'produto': 'Cappuccino',     'insumos': [{'nome': 'Café em Grãos',   'gram': 4.5,  'doses_pct': 222},
                                                                         {'nome': 'Cappuccino (pó)', 'gram': 22.6, 'doses_pct': 57}]},
    {'col': 'cafe_leite',      'produto': 'Café com Leite', 'insumos': [{'nome': 'Cappuccino (pó)', 'gram': 23.7, 'doses_pct': 54}]},
    {'col': 'cafe_leite_curto','produto': 'Café c/L Curto', 'insumos': [{'nome': 'Cappuccino (pó)', 'gram': 11.0, 'doses_pct': 118}]},
    {'col': 'achoc_kitkat',    'produto': 'Achoc. KitKat',  'insumos': [{'nome': 'Kit Kat',          'gram': 25.0, 'doses_pct': 52}]},
    {'col': 'capp_alpino',     'produto': 'Capp. Alpino',   'insumos': [{'nome': 'Café em Grãos',   'gram': 4.5,  'doses_pct': 222},
                                                                         {'nome': 'Alpino',           'gram': 28.0, 'doses_pct': 46}]},
    {'col': 'achoc_alpino',    'produto': 'Achoc. Alpino',  'insumos': [{'nome': 'Alpino',           'gram': 28.0, 'doses_pct': 46}]},
    {'col': 'mocaccino_2f',    'produto': 'Mocaccino 2F',   'insumos': [{'nome': 'Café em Grãos',   'gram': 4.5,  'doses_pct': 222},
                                                                         {'nome': 'Dois Frades',      'gram': 25.0, 'doses_pct': 52}]},
    {'col': 'achoc_2f',        'produto': 'Achoc. 2F',      'insumos': [{'nome': 'Dois Frades',      'gram': 25.0, 'doses_pct': 52}]},
]

def _calc_custo_dose():
    """Calcula custo por dose a partir dos preços dos pacotes e composição."""
    preco_pct = {ins['nome']: ins['rs_cx'] / ins['pct_cx'] for ins in CAFE_FICHA_INSUMOS}
    custo = {}
    for item in CAFE_FICHA_COMPOSICAO:
        total = sum(preco_pct.get(ins['nome'], 0) / ins['doses_pct'] for ins in item['insumos'])
        custo[item['col']] = round(total, 4)
    return custo

CAFE_CUSTO_DOSE = _calc_custo_dose()
CAFE_PRECO_VENDA = {
    'expresso': 2.50, 'curto': 2.10, 'duplo': 2.90, 'americano': 3.10,
    'capuccino': 3.10, 'cafe_leite': 3.10, 'cafe_leite_curto': 3.10,
    'achoc_kitkat': 4.50, 'capp_alpino': 4.50, 'achoc_alpino': 4.10,
    'mocaccino_2f': 3.90, 'achoc_2f': 4.50,
}
CUSTO_COPO = 0.30

# Preços zerados por máquina (consumo interno / gratuito)
CAFE_PRECO_OVERRIDE = {
    3: {'expresso': 0, 'curto': 0},                      # Português CC
    4: {col: 0 for col, _ in NESTLE_BEBIDAS},            # Português Diretoria — tudo gratuito
}

def _tabela_cafe(expresso, curto, duplo, americano, capuccino, cafe_leite, cafe_leite_curto, especiais):
    return {'expresso': expresso, 'curto': curto, 'duplo': duplo, 'americano': americano,
            'capuccino': capuccino, 'cafe_leite': cafe_leite, 'cafe_leite_curto': cafe_leite_curto,
            'achoc_kitkat': especiais, 'capp_alpino': especiais, 'achoc_alpino': especiais,
            'mocaccino_2f': especiais, 'achoc_2f': especiais}

# Tabelas de preço por máquina com data de início (vale para leituras com data >= início).
# Máquinas fora da tabela usam CAFE_PRECO_OVERRIDE / CAFE_PRECO_VENDA.
CAFE_PRECO_VIGENCIAS = [
    ('2026-10-22', {
        1: _tabela_cafe(2.50, 2.10, 2.90, 3.10, 3.10, 3.10, 3.10, 9.00),  # Amaro CC
        2: _tabela_cafe(2.50, 2.10, 2.90, 3.10, 3.10, 3.10, 3.10, 9.00),  # Amaro CO
        3: _tabela_cafe(0.00, 0.00, 5.00, 6.00, 9.00, 8.00, 6.50, 9.00),  # Português CC
        5: _tabela_cafe(3.50, 3.50, 5.00, 6.00, 9.00, 8.00, 6.50, 9.00),  # Português CO
        6: _tabela_cafe(2.30, 2.30, 2.90, 3.10, 3.70, 3.60, 3.60, 9.00),  # Izabel
    }),
]


def _preco_cafe(mid, col, data):
    for inicio, tabela in sorted(CAFE_PRECO_VIGENCIAS, reverse=True):
        if data >= inicio and mid in tabela:
            return tabela[mid][col]
    return CAFE_PRECO_OVERRIDE.get(mid, {}).get(col, CAFE_PRECO_VENDA.get(col, 0))


CAFE_PDVS = {
    'Amaro':    {'label': 'Amaro',     'cor': '#1a3a5c', 'maquinas': [1, 2]},
    'Portugues':{'label': 'Português', 'cor': '#375623', 'maquinas': [3, 4, 5]},
    'Izabel':   {'label': 'Izabel',    'cor': '#5a1a3a', 'maquinas': [6]},
}

CAFE_LOCAIS_PDV    = ['Amaro', 'Portugues', 'Izabel']
CAFE_LOCAIS_TODOS  = ['Central', 'Amaro', 'Portugues', 'Izabel']
CAFE_ALERTA_PCT    = 0.5   # alerta de reposição abaixo de 0.5 pacote estimado
CAFE_ATENCAO_PCT   = 1.0   # atenção abaixo de 1 pacote


def _consumo_insumos_periodo(db, pdv, desde, ate=None):
    """Consumo de insumos (kg) de um PDV no período (desde exclusive, ate inclusive).
    Retorna {nome_insumo: kg}."""
    if ate is None:
        ate = date.today().isoformat()
    comp_map = {item['col']: item['insumos'] for item in CAFE_FICHA_COMPOSICAO}
    insumo_g = {}
    maquinas = db.execute(
        "SELECT id FROM cafe_maquinas WHERE pdv=? AND tipo!='bbc'", (pdv,)
    ).fetchall()
    for m in maquinas:
        mid = m['id']
        baseline = db.execute(
            "SELECT * FROM cafe_leituras_calc WHERE maquina_id=? AND data<=? ORDER BY data DESC LIMIT 1",
            (mid, desde)
        ).fetchone()
        readings = db.execute(
            "SELECT * FROM cafe_leituras_calc WHERE maquina_id=? AND data>? AND data<=? ORDER BY data ASC",
            (mid, desde, ate)
        ).fetchall()
        if not readings:
            continue
        prev = {col: ((baseline[col] or 0) if baseline else 0) for col, _ in NESTLE_BEBIDAS}
        for r in readings:
            for col, _ in NESTLE_BEBIDAS:
                v = r[col] or 0
                delta = max(v - prev[col], 0)
                prev[col] = v if v > 0 else prev[col]
                if delta > 0 and col in comp_map:
                    for ins in comp_map[col]:
                        insumo_g[ins['nome']] = insumo_g.get(ins['nome'], 0) + delta * ins['gram']
    return {nome: round(g / 1000, 4) for nome, g in insumo_g.items()}


# ── Lançamento de Pedidos ────────────────────────────────────────────────────

@app.route('/pedidos')
def pedidos_lista():
    return redirect(url_for('oc_lista'))  # substituído por Pedidos de Compra (16/12/2026)
    from datetime import datetime as _dt
    db = get_db()
    pedidos = db.execute('''
        SELECT p.*, f.nome AS fornecedor_nome
        FROM pedidos p
        JOIN ep_fornecedores f ON f.id = p.fornecedor_id
        ORDER BY p.status ASC, p.data_prevista ASC, p.id DESC
    ''').fetchall()
    em_aberto = sum(1 for p in pedidos if p['status'] == 'aberto')
    db.close()
    now = _dt.now()
    return render_template('pedidos_lista.html', pedidos=pedidos, em_aberto=em_aberto,
                           now_date=now.strftime('%Y-%m-%d'), now_time=now.strftime('%H:%M'))


@app.route('/pedidos/novo', methods=['GET', 'POST'])
def pedidos_novo():
    db = get_db()
    fornecedores = db.execute("SELECT * FROM ep_fornecedores WHERE ativo=1 ORDER BY nome COLLATE NOCASE").fetchall()
    if request.method == 'POST':
        forn_id       = request.form.get('fornecedor_id')
        valor_prev    = request.form.get('valor_previsto', '').replace(',', '.') or None
        data_prev     = request.form.get('data_prevista') or None
        obs           = request.form.get('obs', '').strip()
        if valor_prev:
            try:
                valor_prev = float(valor_prev)
            except ValueError:
                valor_prev = None
        db.execute(
            'INSERT INTO pedidos (fornecedor_id, valor_previsto, data_prevista, obs) VALUES (?,?,?,?)',
            (forn_id, valor_prev, data_prev, obs)
        )
        db.commit()
        db.close()
        flash('Pedido lançado com sucesso.', 'success')
        return redirect(url_for('pedidos_lista'))
    db.close()
    return render_template('pedidos_form.html', fornecedores=fornecedores, pedido=None)


@app.route('/pedidos/<int:id>/editar', methods=['GET', 'POST'])
def pedidos_editar(id):
    db = get_db()
    pedido = db.execute('SELECT * FROM pedidos WHERE id=?', (id,)).fetchone()
    fornecedores = db.execute("SELECT * FROM ep_fornecedores WHERE ativo=1 ORDER BY nome COLLATE NOCASE").fetchall()
    if not pedido:
        db.close()
        flash('Pedido não encontrado.', 'danger')
        return redirect(url_for('pedidos_lista'))
    if request.method == 'POST':
        forn_id    = request.form.get('fornecedor_id')
        valor_prev = request.form.get('valor_previsto', '').replace(',', '.') or None
        data_prev  = request.form.get('data_prevista') or None
        obs        = request.form.get('obs', '').strip()
        if valor_prev:
            try:
                valor_prev = float(valor_prev)
            except ValueError:
                valor_prev = None
        db.execute(
            'UPDATE pedidos SET fornecedor_id=?, valor_previsto=?, data_prevista=?, obs=? WHERE id=?',
            (forn_id, valor_prev, data_prev, obs, id)
        )
        db.commit()
        db.close()
        flash('Pedido atualizado.', 'success')
        return redirect(url_for('pedidos_lista'))
    db.close()
    return render_template('pedidos_form.html', fornecedores=fornecedores, pedido=pedido)


@app.route('/pedidos/<int:id>/receber', methods=['POST'])
def pedidos_receber(id):
    from datetime import datetime as _dt
    recebido_por = request.form.get('recebido_por', '').strip()
    data_rec = request.form.get('data_recebimento', '').strip()
    hora_rec = request.form.get('hora_recebimento', '').strip()
    if data_rec and hora_rec:
        recebido_em = f"{data_rec} {hora_rec}"
    elif data_rec:
        recebido_em = data_rec
    else:
        recebido_em = _dt.now().strftime('%Y-%m-%d %H:%M')
    db = get_db()
    db.execute('''
        UPDATE pedidos SET status='recebido', recebido_por=?, recebido_em=? WHERE id=?
    ''', (recebido_por, recebido_em, id))
    db.commit()
    db.close()
    flash('Pedido marcado como recebido.', 'success')
    return redirect(url_for('pedidos_lista'))


@app.route('/pedidos/<int:id>/reabrir', methods=['POST'])
def pedidos_reabrir(id):
    db = get_db()
    db.execute("UPDATE pedidos SET status='aberto', recebido_por=NULL, recebido_em=NULL WHERE id=?", (id,))
    db.commit()
    db.close()
    flash('Pedido reaberto.', 'warning')
    return redirect(url_for('pedidos_lista'))


@app.route('/pedidos/<int:id>/excluir', methods=['POST'])
def pedidos_excluir(id):
    db = get_db()
    db.execute('DELETE FROM pedidos WHERE id=?', (id,))
    db.commit()
    db.close()
    flash('Pedido excluído.', 'success')
    return redirect(url_for('pedidos_lista'))


# ── Entrada Produtos ──────────────────────────────────────────────────────────

@app.route('/api/pedidos-abertos/<int:forn_id>')
def api_pedidos_abertos(forn_id):
    from flask import jsonify
    db = get_db()
    rows = db.execute('''
        SELECT id, data_prevista, valor_previsto, obs
        FROM pedidos
        WHERE fornecedor_id=? AND status='aberto'
        ORDER BY data_prevista ASC, id DESC
    ''', (forn_id,)).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@app.route('/entrada-produtos')
def ep_lista():
    from datetime import date as _date
    db = get_db()
    for col_sql in [
        'ALTER TABLE ep_lancamentos ADD COLUMN pedido_id INTEGER REFERENCES pedidos(id)',
        'ALTER TABLE ep_lancamentos ADD COLUMN data_prevista_pgto TEXT',
    ]:
        try:
            db.execute(col_sql); db.commit()
        except Exception:
            pass
    try:
        rows = db.execute('''
            SELECT l.*, f.nome AS fornecedor_nome,
                   p.data_prevista AS ped_data, p.valor_previsto AS ped_valor
            FROM ep_lancamentos l
            JOIN ep_fornecedores f ON f.id = l.fornecedor_id
            LEFT JOIN pedidos p ON p.id = l.pedido_id
            ORDER BY l.data_entrada DESC, l.id DESC
        ''').fetchall()
    except Exception:
        rows = db.execute('''
            SELECT l.*, f.nome AS fornecedor_nome
            FROM ep_lancamentos l
            JOIN ep_fornecedores f ON f.id = l.fornecedor_id
            ORDER BY l.data_entrada DESC, l.id DESC
        ''').fetchall()
    lancamentos = [{**dict(r), 'data_prevista_pgto': dict(r).get('data_prevista_pgto')} for r in rows]
    pendentes = sum(1 for r in lancamentos if not r['confirmado_fin'])
    db.close()
    return render_template('ep_lista.html', lancamentos=lancamentos, pendentes=pendentes,
                           hoje=str(_date.today()))


@app.route('/entrada-produtos/novo', methods=['GET', 'POST'])
def ep_novo():
    from datetime import datetime as _dt
    db = get_db()
    fornecedores = db.execute("SELECT * FROM ep_fornecedores WHERE ativo=1 ORDER BY nome COLLATE NOCASE").fetchall()
    if request.method == 'POST':
        forn_id   = request.form.get('fornecedor_id')
        data_e    = request.form.get('data_entrada')
        num_nf    = request.form.get('numero_nf', '').strip()
        valor     = request.form.get('valor', '').replace(',', '.')
        tipo_pag  = request.form.get('tipo_pagamento', 'prazo')
        pago      = 1 if request.form.get('pago') else 0
        obs       = request.form.get('obs', '').strip()
        pedido_id = request.form.get('pedido_id') or None
        parcelas  = int(request.form.get('parcelas') or 1)
        try:
            valor = float(valor)
        except ValueError:
            flash('Valor inválido.', 'danger')
            db.close()
            return render_template('ep_form.html', fornecedores=fornecedores, lancamento=None)

        if tipo_pag == 'prazo' and parcelas > 1:
            valor_parcela = round(valor / parcelas, 2)
            for i in range(parcelas):
                data_venc_i = request.form.get(f'data_vencimento_{i}') or None
                obs_parcela = f'Parcela {i+1}/{parcelas}' + (f' — {obs}' if obs else '')
                db.execute('''
                    INSERT INTO ep_lancamentos
                      (fornecedor_id, data_entrada, numero_nf, valor, tipo_pagamento, data_vencimento, pago, obs, pedido_id)
                    VALUES (?,?,?,?,?,?,?,?,?)
                ''', (forn_id, data_e, num_nf, valor_parcela, tipo_pag, data_venc_i, pago, obs_parcela, pedido_id if i == 0 else None))
        else:
            data_venc = request.form.get('data_vencimento_0') or None
            db.execute('''
                INSERT INTO ep_lancamentos
                  (fornecedor_id, data_entrada, numero_nf, valor, tipo_pagamento, data_vencimento, pago, obs, pedido_id)
                VALUES (?,?,?,?,?,?,?,?,?)
            ''', (forn_id, data_e, num_nf, valor, tipo_pag, data_venc, pago, obs, pedido_id))

        if pedido_id:
            db.execute('''
                UPDATE pedidos SET status='recebido', recebido_por='Entrada Produtos', recebido_em=?
                WHERE id=? AND status='aberto'
            ''', (_dt.now().strftime('%Y-%m-%d %H:%M'), pedido_id))
        db.commit()
        db.close()
        msg = f'{parcelas} parcelas registradas.' if parcelas > 1 else 'Lançamento registrado com sucesso.'
        flash(msg + (' Pedido dado como recebido.' if pedido_id else ''), 'success')
        return redirect(url_for('ep_lista'))
    db.close()
    return render_template('ep_form.html', fornecedores=fornecedores, lancamento=None)


@app.route('/entrada-produtos/<int:id>/editar', methods=['GET', 'POST'])
def ep_editar(id):
    db = get_db()
    lancamento = db.execute('SELECT * FROM ep_lancamentos WHERE id=?', (id,)).fetchone()
    fornecedores = db.execute("SELECT * FROM ep_fornecedores WHERE ativo=1 ORDER BY nome COLLATE NOCASE").fetchall()
    if not lancamento:
        db.close()
        flash('Lançamento não encontrado.', 'danger')
        return redirect(url_for('ep_lista'))
    if request.method == 'POST':
        forn_id   = request.form.get('fornecedor_id')
        data_e    = request.form.get('data_entrada')
        num_nf    = request.form.get('numero_nf', '').strip()
        valor     = request.form.get('valor', '').replace(',', '.')
        tipo_pag  = request.form.get('tipo_pagamento', 'prazo')
        data_venc = request.form.get('data_vencimento') or None
        pago      = 1 if request.form.get('pago') else 0
        obs       = request.form.get('obs', '').strip()
        try:
            valor = float(valor)
        except ValueError:
            flash('Valor inválido.', 'danger')
            db.close()
            return render_template('ep_form.html', fornecedores=fornecedores, lancamento=lancamento)
        db.execute('''
            UPDATE ep_lancamentos SET
              fornecedor_id=?, data_entrada=?, numero_nf=?, valor=?,
              tipo_pagamento=?, data_vencimento=?, pago=?, obs=?
            WHERE id=?
        ''', (forn_id, data_e, num_nf, valor, tipo_pag, data_venc, pago, obs, id))
        db.commit()
        db.close()
        flash('Lançamento atualizado.', 'success')
        return redirect(url_for('ep_lista'))
    db.close()
    return render_template('ep_form.html', fornecedores=fornecedores, lancamento=lancamento)


@app.route('/entrada-produtos/<int:id>/confirmar', methods=['POST'])
def ep_confirmar(id):
    from datetime import datetime as _dt
    db = get_db()
    db.execute('''
        UPDATE ep_lancamentos SET confirmado_fin=1, confirmado_fin_em=?
        WHERE id=?
    ''', (_dt.now().strftime('%Y-%m-%d %H:%M:%S'), id))
    db.commit()
    db.close()
    flash('Lançamento confirmado pelo financeiro.', 'success')
    return redirect(url_for('ep_lista'))


@app.route('/entrada-produtos/<int:id>/toggle-pago', methods=['POST'])
def ep_toggle_pago(id):
    db = get_db()
    db.execute('UPDATE ep_lancamentos SET pago = 1 - pago WHERE id=?', (id,))
    db.commit()
    db.close()
    return redirect(url_for('ep_lista'))


@app.route('/entrada-produtos/<int:id>/desconfirmar', methods=['POST'])
def ep_desconfirmar(id):
    db = get_db()
    db.execute('UPDATE ep_lancamentos SET confirmado_fin=0, confirmado_fin_em=NULL WHERE id=?', (id,))
    db.commit()
    db.close()
    flash('Confirmação desfeita.', 'warning')
    return redirect(url_for('ep_lista'))


@app.route('/entrada-produtos/<int:id>/excluir', methods=['POST'])
def ep_excluir(id):
    db = get_db()
    db.execute('DELETE FROM ep_lancamentos WHERE id=?', (id,))
    db.commit()
    db.close()
    flash('Lançamento excluído.', 'success')
    return redirect(url_for('ep_lista'))


@app.route('/entrada-produtos/fornecedores', methods=['GET', 'POST'])
def ep_fornecedores():
    db = get_db()
    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        next_url = request.form.get('next') or url_for('ep_fornecedores')
        if nome:
            try:
                db.execute('INSERT INTO ep_fornecedores (nome) VALUES (?)', (nome,))
                db.commit()
                flash(f'Fornecedor "{nome}" cadastrado.', 'success')
            except Exception:
                flash(f'Fornecedor "{nome}" já existe.', 'warning')
        return redirect(next_url)
    fornecedores = db.execute('SELECT * FROM ep_fornecedores ORDER BY nome COLLATE NOCASE').fetchall()
    db.close()
    return render_template('ep_fornecedores.html', fornecedores=fornecedores)


@app.route('/entrada-produtos/fornecedores/<int:id>/toggle', methods=['POST'])
def ep_fornecedor_toggle(id):
    db = get_db()
    db.execute('UPDATE ep_fornecedores SET ativo = 1 - ativo WHERE id=?', (id,))
    db.commit()
    db.close()
    next_url = request.form.get('next') or url_for('ep_fornecedores')
    return redirect(next_url)


@app.route('/entrada-produtos/fornecedores/<int:id>/set-tipo', methods=['POST'])
def ep_fornecedor_set_tipo(id):
    tipo = request.form.get('tipo', 'custo')
    if tipo not in ('custo', 'despesa'):
        tipo = 'custo'
    db = get_db()
    try:
        db.execute('ALTER TABLE ep_fornecedores ADD COLUMN tipo TEXT DEFAULT \'custo\'')
        db.commit()
    except Exception:
        pass
    db.execute('UPDATE ep_fornecedores SET tipo=? WHERE id=?', (tipo, id))
    db.commit()
    db.close()
    return redirect(request.form.get('next') or url_for('ep_fornecedores'))


@app.route('/entrada-produtos/fornecedores/<int:id>/renomear', methods=['POST'])
def ep_fornecedor_renomear(id):
    nome = request.form.get('nome', '').strip()
    next_url = request.form.get('next') or url_for('ep_fornecedores')
    if nome:
        db = get_db()
        try:
            db.execute('UPDATE ep_fornecedores SET nome=? WHERE id=?', (nome, id))
            db.commit()
            flash(f'Fornecedor renomeado para "{nome}".', 'success')
        except Exception:
            flash('Já existe um fornecedor com esse nome.', 'warning')
        db.close()
    return redirect(next_url)




@app.route('/cafe')
def cafe_lista():
    db = get_db()
    maquinas = db.execute("SELECT * FROM cafe_maquinas WHERE tipo != 'bbc' ORDER BY id").fetchall()
    resumo = []
    for m in maquinas:
        ultima = db.execute(
            'SELECT * FROM cafe_leituras_calc WHERE maquina_id=? ORDER BY data DESC LIMIT 1', (m['id'],)
        ).fetchone()
        n_dias = db.execute(
            'SELECT COUNT(*) FROM cafe_leituras WHERE maquina_id=?', (m['id'],)
        ).fetchone()[0]
        primeira = db.execute(
            'SELECT data FROM cafe_leituras WHERE maquina_id=? ORDER BY data ASC LIMIT 1', (m['id'],)
        ).fetchone()
        bebidas = BBC_BEBIDAS if m['tipo'] == 'bbc' else NESTLE_BEBIDAS
        total_acum = None
        if ultima:
            vals = [ultima[col] for col, _ in bebidas if ultima[col] is not None]
            if vals:
                total_acum = sum(vals)
        # Consumo do último dia (delta: última - penúltima leitura)
        penultima = db.execute(
            'SELECT * FROM cafe_leituras_calc WHERE maquina_id=? ORDER BY data DESC LIMIT 1 OFFSET 1', (m['id'],)
        ).fetchone()
        consumo_ultimo_dia = None
        if ultima and penultima:
            delta = sum(
                max(ultima[col] - penultima[col], 0)
                for col, _ in bebidas
                if ultima[col] is not None and penultima[col] is not None
            )
            consumo_ultimo_dia = delta
        resumo.append({
            'maquina': m,
            'ultima': ultima,
            'n_dias': n_dias,
            'primeira_data': primeira['data'] if primeira else None,
            'total_acum': total_acum,
            'consumo_ultimo_dia': consumo_ultimo_dia,
        })
    # Histórico diário consolidado (deltas de todas as máquinas)
    def _deltas_maq(rows_maq):
        prev = {col: None for col, _ in NESTLE_BEBIDAS}
        dias = {}
        for r in sorted(rows_maq, key=lambda x: x['data']):
            d_row = {}
            for col, _ in NESTLE_BEBIDAS:
                v, p = r[col], prev[col]
                d_row[col] = max(v - p, 0) if v is not None and p is not None else 0
                if v is not None: prev[col] = v
            dias[r['data']] = d_row
        return dias

    todas_leituras = db.execute(
        "SELECT * FROM cafe_leituras_calc l JOIN cafe_maquinas m ON l.maquina_id=m.id WHERE m.tipo!='bbc' ORDER BY l.maquina_id, l.data"
    ).fetchall()
    por_maquina = {}
    for r in todas_leituras:
        por_maquina.setdefault(r['maquina_id'], []).append(r)

    maq_pdv = {r['maquina_id']: r['pdv'] for r in todas_leituras}

    hist_consolidado = {}  # {data: {col: total}}
    hist_por_pdv = {}      # {pdv: {data: {col: total}}}
    for mid, rows_m in por_maquina.items():
        pdv = maq_pdv.get(mid, 'Outro')
        for data, d_row in _deltas_maq(rows_m).items():
            if data not in hist_consolidado:
                hist_consolidado[data] = {col: 0 for col, _ in NESTLE_BEBIDAS}
            for col, _ in NESTLE_BEBIDAS:
                hist_consolidado[data][col] += d_row.get(col, 0)
            if pdv not in hist_por_pdv:
                hist_por_pdv[pdv] = {}
            if data not in hist_por_pdv[pdv]:
                hist_por_pdv[pdv][data] = {col: 0 for col, _ in NESTLE_BEBIDAS}
            for col, _ in NESTLE_BEBIDAS:
                hist_por_pdv[pdv][data][col] += d_row.get(col, 0)

    historico = [
        {'data': d, **hist_consolidado[d],
         'total': sum(hist_consolidado[d][col] for col, _ in NESTLE_BEBIDAS)}
        for d in sorted(hist_consolidado.keys(), reverse=True)
        if sum(hist_consolidado[d][col] for col, _ in NESTLE_BEBIDAS) > 0
    ]

    # Pacotes consumidos no último dia, por PDV
    insumo_map_fi = {i['nome']: i for i in CAFE_FICHA_INSUMOS}
    ultima_data_hist = historico[0]['data'] if historico else None
    pacotes_por_pdv = {}
    if ultima_data_hist:
        for pdv, hist_pdv in sorted(hist_por_pdv.items()):
            doses_pdv = hist_pdv.get(ultima_data_hist, {})
            insumo_g = {}
            for item in CAFE_FICHA_COMPOSICAO:
                doses = doses_pdv.get(item['col'], 0)
                for ins in item['insumos']:
                    insumo_g[ins['nome']] = insumo_g.get(ins['nome'], 0) + doses * ins['gram']
            pcts = []
            for nome, g in sorted(insumo_g.items()):
                if g == 0:
                    continue
                info = insumo_map_fi.get(nome, {})
                tam_g = info.get('tam_kg', 1.0) * 1000
                pcts.append({'nome': nome, 'g': round(g), 'pct': g / tam_g})
            if pcts:
                pacotes_por_pdv[pdv] = pcts
    pacotes_dia = []  # mantido para compatibilidade

    # Custo do dia (R$) — soma de pct * R$/PCT por insumo
    rs_pct_map = {i['nome']: i['rs_cx'] / i['pct_cx'] for i in CAFE_FICHA_INSUMOS}
    custo_dia_por_insumo = {}
    custo_dia_total = 0.0
    if ultima_data_hist:
        for pdv, pcts in pacotes_por_pdv.items():
            for p in pcts:
                rs = rs_pct_map.get(p['nome'], 0.0)
                custo = p['pct'] * rs
                custo_dia_por_insumo[p['nome']] = custo_dia_por_insumo.get(p['nome'], 0.0) + custo
                custo_dia_total += custo

    # Histórico diário de pacotes — todos os PDVs somados, por data
    all_dates_hist = set()
    for hist_pdv in hist_por_pdv.values():
        all_dates_hist.update(hist_pdv.keys())
    # todos os insumos que aparecem
    all_insumos_hist = sorted({ins['nome'] for item in CAFE_FICHA_COMPOSICAO for ins in item['insumos']})
    pacotes_historico = []
    for data in sorted(all_dates_hist, reverse=True):
        insumo_g = {}
        for pdv, hist_pdv in hist_por_pdv.items():
            doses_pdv = hist_pdv.get(data, {})
            for item in CAFE_FICHA_COMPOSICAO:
                doses = doses_pdv.get(item['col'], 0)
                for ins in item['insumos']:
                    insumo_g[ins['nome']] = insumo_g.get(ins['nome'], 0) + doses * ins['gram']
        itens = {}
        for nome, g in insumo_g.items():
            if g == 0:
                continue
            info = insumo_map_fi.get(nome, {})
            tam_g = (info.get('tam_kg', 1.0) or 1.0) * 1000
            itens[nome] = {'g': round(g), 'pct': g / tam_g}
        if itens:
            pacotes_historico.append({'data': data, 'itens': itens})

    # Tendência semanal por insumo
    from datetime import datetime, timedelta
    def _iso_week(data_str):
        d = datetime.strptime(data_str, '%Y-%m-%d').date()
        iso = d.isocalendar()
        return f'{iso[0]}-S{iso[1]:02d}'
    def _week_label(data_str):
        d = datetime.strptime(data_str, '%Y-%m-%d').date()
        # segunda-feira da semana
        seg = d - timedelta(days=d.weekday())
        dom = seg + timedelta(days=6)
        return f'{seg.strftime("%d/%m")}–{dom.strftime("%d/%m")}'

    semanas_pct = {}  # {iso_week: {insumo: pct_total}}
    semanas_label = {}
    for linha in pacotes_historico:
        wk = _iso_week(linha['data'])
        semanas_label[wk] = _week_label(linha['data'])
        if wk not in semanas_pct:
            semanas_pct[wk] = {}
        for nome, vals in linha['itens'].items():
            semanas_pct[wk][nome] = semanas_pct[wk].get(nome, 0.0) + vals['pct']

    semanas_ord = sorted(semanas_pct.keys())
    tendencia_semanas = []  # lista de {label, insumos: {nome: {pct, delta, trend}}}
    for i, wk in enumerate(semanas_ord):
        prev_wk = semanas_ord[i-1] if i > 0 else None
        insumos_t = {}
        for nome in all_insumos_hist:
            pct = semanas_pct[wk].get(nome, 0.0)
            prev_pct = semanas_pct[prev_wk].get(nome, 0.0) if prev_wk else None
            if prev_pct is not None and prev_pct > 0:
                delta_pct = ((pct - prev_pct) / prev_pct) * 100
                trend = 'up' if delta_pct > 5 else ('down' if delta_pct < -5 else 'stable')
            else:
                delta_pct = None
                trend = 'new'
            insumos_t[nome] = {'pct': pct, 'delta_pct': delta_pct, 'trend': trend}
        tendencia_semanas.append({'wk': wk, 'label': semanas_label[wk], 'insumos': insumos_t})
    tendencia_semanas = list(reversed(tendencia_semanas))  # mais recente primeiro

    # Consolidado geral
    ultima_data = max((r['ultima']['data'] for r in resumo if r['ultima']), default=None)
    # doses_hoje = total do hist_consolidado na ultima_data (mesma lógica da tabela)
    doses_hoje = historico[0]['total'] if historico else 0
    # total_periodo = soma de todos os deltas de todos os dias (historico já calculado)
    total_periodo = sum(h['total'] for h in historico)
    pdv_resumo  = {}
    for r in resumo:
        if not r['ultima'] or r['ultima']['data'] != ultima_data:
            continue
        pdv = r['maquina']['pdv']
        pdv_resumo.setdefault(pdv, {'hoje': 0})
        pdv_resumo[pdv]['hoje'] += r['consumo_ultimo_dia'] or 0

    db.close()
    return render_template('cafe_lista.html', resumo=resumo,
                           doses_hoje=doses_hoje, total_periodo=total_periodo,
                           ultima_data=ultima_data, pdv_resumo=pdv_resumo,
                           historico=historico, bebidas=NESTLE_BEBIDAS,
                           pacotes_dia=pacotes_dia, pacotes_por_pdv=pacotes_por_pdv,
                           pacotes_historico=pacotes_historico, all_insumos_hist=all_insumos_hist,
                           custo_dia_total=custo_dia_total, custo_dia_por_insumo=custo_dia_por_insumo,
                           tendencia_semanas=tendencia_semanas)

@app.route('/cafe/maquina/<int:mid>')
def cafe_maquina(mid):
    db = get_db()
    maquina = db.execute('SELECT * FROM cafe_maquinas WHERE id=?', (mid,)).fetchone()
    if not maquina:
        db.close(); return redirect(url_for('cafe_lista'))

    filtro_de  = request.args.get('de', '')
    filtro_ate = request.args.get('ate', '')

    # Buscar todos os registros para calcular deltas corretamente (inclui o anterior ao filtro)
    all_rows = db.execute(
        'SELECT * FROM cafe_leituras_calc WHERE maquina_id=? ORDER BY data ASC', (mid,)
    ).fetchall()

    bebidas = BBC_BEBIDAS if maquina['tipo'] == 'bbc' else NESTLE_BEBIDAS
    dias_todos = []
    prev = {col: None for col, _ in bebidas}
    for r in all_rows:
        deltas = {}
        for col, label in bebidas:
            v = r[col]
            p = prev[col]
            if v is not None and p is not None:
                d = v - p
                deltas[col] = d if d >= 0 else None
            else:
                deltas[col] = None
            if v is not None:
                prev[col] = v
        dias_todos.append({'row': r, 'deltas': deltas})

    # Aplicar filtro de período
    dias = [d for d in dias_todos
            if (not filtro_de  or d['row']['data'] >= filtro_de)
            and (not filtro_ate or d['row']['data'] <= filtro_ate)]

    data_min = all_rows[0]['data'] if all_rows else ''
    data_max = all_rows[-1]['data'] if all_rows else ''

    db.close()
    return render_template('cafe_maquina.html', maquina=maquina, dias=dias,
                           bebidas=bebidas,
                           filtro_de=filtro_de, filtro_ate=filtro_ate,
                           data_min=data_min, data_max=data_max)

@app.route('/cafe/ficha')
def cafe_ficha():
    preco_pct = {ins['nome']: ins['rs_cx'] / ins['pct_cx'] for ins in CAFE_FICHA_INSUMOS}
    insumos = [{**ins, 'rs_pct': ins['rs_cx'] / ins['pct_cx']} for ins in CAFE_FICHA_INSUMOS]
    # Enriquecer composição com custo por insumo e total do produto
    composicao = []
    for item in CAFE_FICHA_COMPOSICAO:
        ins_enrich = []
        total = 0.0
        for ins in item['insumos']:
            custo = preco_pct.get(ins['nome'], 0) / ins['doses_pct']
            total += custo
            ins_enrich.append({**ins, 'custo_dose': custo})
        composicao.append({**item, 'insumos': ins_enrich, 'custo_total': total})
    from datetime import date as _date
    hoje = _date.today().isoformat()
    maquinas_preco = [(1, 'Amaro CC'), (2, 'Amaro CO'), (3, 'Português CC'),
                      (5, 'Português CO'), (4, 'Português Diretoria'), (6, 'Izabel')]
    bebidas_custo = []
    for col, label in NESTLE_BEBIDAS:
        custo = CAFE_CUSTO_DOSE.get(col)
        if not custo:
            continue
        custo_total = custo + CUSTO_COPO
        precos = []
        for mid, _ in maquinas_preco:
            p = _preco_cafe(mid, col, hoje)
            precos.append((p, (p - custo_total) / p * 100 if p else None))
        bebidas_custo.append((label, custo, custo_total, precos))
    vigencia = max((ini for ini, _ in CAFE_PRECO_VIGENCIAS if ini <= hoje), default=None)
    return render_template('cafe_ficha.html',
                           insumos=insumos,
                           composicao=composicao,
                           bebidas_custo=bebidas_custo,
                           maquinas_preco=maquinas_preco,
                           vigencia=vigencia,
                           custo_copo=CUSTO_COPO)

@app.route('/cafe/consolidado')
def cafe_consolidado():
    db = get_db()
    filtro_de  = request.args.get('de', '')
    filtro_ate = request.args.get('ate', '')

    resultado = {}
    for pdv_key, pdv_info in CAFE_PDVS.items():
        maquina_ids = pdv_info['maquinas']
        ph = ','.join('?' * len(maquina_ids))

        maquinas_info = {r['id']: dict(r) for r in db.execute(
            f'SELECT * FROM cafe_maquinas WHERE id IN ({ph})', maquina_ids).fetchall()}

        all_rows = db.execute(
            f'SELECT * FROM cafe_leituras_calc WHERE maquina_id IN ({ph}) ORDER BY maquina_id, data ASC',
            maquina_ids).fetchall()

        # Calcular deltas por máquina
        deltas_por_maquina = {}
        for r in all_rows:
            mid = r['maquina_id']
            if mid not in deltas_por_maquina:
                deltas_por_maquina[mid] = {'prev': {col: None for col, _ in NESTLE_BEBIDAS}, 'dias': {}}
            state = deltas_por_maquina[mid]
            d_row = {}
            for col, _ in NESTLE_BEBIDAS:
                v = r[col]
                p = state['prev'][col]
                if v is not None and p is not None:
                    d = v - p
                    d_row[col] = d if d >= 0 else 0
                else:
                    d_row[col] = 0
                if v is not None:
                    state['prev'][col] = v
            state['dias'][r['data']] = d_row

        todas_datas = sorted({r['data'] for r in all_rows})

        def _filtrar_dias(dias_dict):
            result = []
            for data in todas_datas:
                if filtro_de and data < filtro_de: continue
                if filtro_ate and data > filtro_ate: continue
                if data not in dias_dict: continue
                totais = dias_dict[data]
                result.append({'data': data, 'totais': totais, 'total': sum(totais.values())})
            return result

        # Dados por máquina individual
        maquinas_dados = []
        for mid in maquina_ids:
            if mid not in deltas_por_maquina:
                maquinas_dados.append({'maquina': maquinas_info.get(mid, {}), 'dias': [], 'acum': {col: 0 for col, _ in NESTLE_BEBIDAS}})
                continue
            state = deltas_por_maquina[mid]
            acum_m = {col: (state['prev'][col] or 0) for col, _ in NESTLE_BEBIDAS}
            maquinas_dados.append({'maquina': maquinas_info[mid], 'dias': _filtrar_dias(state['dias']), 'acum': acum_m})

        # Consolidado (soma de todas as máquinas)
        consolidado_dias_raw = {}
        for mid, state in deltas_por_maquina.items():
            for data, d_row in state['dias'].items():
                if data not in consolidado_dias_raw:
                    consolidado_dias_raw[data] = {col: 0 for col, _ in NESTLE_BEBIDAS}
                for col, _ in NESTLE_BEBIDAS:
                    consolidado_dias_raw[data][col] += d_row.get(col, 0)

        acum = {col: 0 for col, _ in NESTLE_BEBIDAS}
        for mid, state in deltas_por_maquina.items():
            for col, _ in NESTLE_BEBIDAS:
                if state['prev'][col] is not None:
                    acum[col] += state['prev'][col]

        resultado[pdv_key] = {
            'info': pdv_info,
            'maquinas': maquinas_dados,
            'dias': _filtrar_dias(consolidado_dias_raw),
            'acum': acum,
            'data_min': todas_datas[0] if todas_datas else '',
            'data_max': todas_datas[-1] if todas_datas else '',
        }

    todas = [v['data_min'] for v in resultado.values() if v['data_min']]
    todas_max = [v['data_max'] for v in resultado.values() if v['data_max']]
    data_min = min(todas) if todas else ''
    data_max = max(todas_max) if todas_max else ''

    db.close()
    return render_template('cafe_consolidado.html',
                           resultado=resultado,
                           bebidas=NESTLE_BEBIDAS,
                           filtro_de=filtro_de, filtro_ate=filtro_ate,
                           data_min=data_min, data_max=data_max)

@app.route('/cafe/financeiro')
def cafe_financeiro():
    db = get_db()
    filtro_de  = request.args.get('de', '')
    filtro_ate = request.args.get('ate', '')

    def _deltas_maquina(rows_maq):
        """Retorna {data: {col: delta}} para uma lista de rows de uma máquina."""
        prev = {col: None for col, _ in NESTLE_BEBIDAS}
        dias = {}
        for r in sorted(rows_maq, key=lambda x: x['data']):
            d_row = {}
            for col, _ in NESTLE_BEBIDAS:
                v = r[col]
                p = prev[col]
                if v is not None and p is not None:
                    d = v - p
                    d_row[col] = d if d >= 0 else 0
                else:
                    d_row[col] = 0
                if v is not None:
                    prev[col] = v
            dias[r['data']] = d_row
        return dias

    def _stats(dias_dict, filtro_de, filtro_ate, mid):
        """Total de doses, receita (preço vigente na data da leitura) e n_dias no período."""
        total = {col: 0 for col, _ in NESTLE_BEBIDAS}
        receita = {col: 0.0 for col, _ in NESTLE_BEBIDAS}
        n_dias = 0
        for data, d_row in dias_dict.items():
            if filtro_de and data < filtro_de: continue
            if filtro_ate and data > filtro_ate: continue
            if sum(d_row.values()) == 0: continue
            n_dias += 1
            for col, _ in NESTLE_BEBIDAS:
                doses = d_row.get(col, 0)
                total[col] += doses
                receita[col] += doses * _preco_cafe(mid, col, data)
        return total, n_dias, receita

    resultado = {}
    for pdv_key, pdv_info in CAFE_PDVS.items():
        maquina_ids = pdv_info['maquinas']
        ph = ','.join('?' * len(maquina_ids))

        maquinas_info = {r['id']: dict(r) for r in db.execute(
            f'SELECT * FROM cafe_maquinas WHERE id IN ({ph})', maquina_ids).fetchall()}

        all_rows = db.execute(
            f'SELECT * FROM cafe_leituras_calc WHERE maquina_id IN ({ph}) ORDER BY maquina_id, data ASC',
            maquina_ids).fetchall()

        rows_por_maquina = {}
        for r in all_rows:
            rows_por_maquina.setdefault(r['maquina_id'], []).append(r)

        def _financeiro(total_doses, n_dias, receita_col):
            rows = []
            totais = {k: 0 for k in ['receita_periodo', 'custo_insumo_periodo', 'custo_copo_periodo',
                                      'custo_total_periodo', 'margem_periodo',
                                      'receita_dia', 'custo_insumo_dia', 'custo_copo_dia',
                                      'custo_total_dia', 'margem_dia']}
            for col, label in NESTLE_BEBIDAS:
                doses_total = total_doses.get(col, 0)
                if doses_total == 0:
                    continue
                avg   = doses_total / n_dias if n_dias else 0
                c_ins = CAFE_CUSTO_DOSE.get(col, 0)
                c_cop = CUSTO_COPO
                c_tot = c_ins + c_cop

                receita_periodo       = receita_col.get(col, 0)
                preco                 = receita_periodo / doses_total
                custo_insumo_periodo  = doses_total * c_ins
                custo_copo_periodo    = doses_total * c_cop
                custo_total_periodo   = doses_total * c_tot
                margem_periodo        = receita_periodo - custo_total_periodo

                receita_dia           = avg * preco
                custo_insumo_dia      = avg * c_ins
                custo_copo_dia        = avg * c_cop
                custo_total_dia       = avg * c_tot
                margem_dia            = receita_dia - custo_total_dia

                margem_pct = (margem_periodo / receita_periodo * 100) if receita_periodo > 0 else 0
                rows.append({
                    'col': col, 'label': label,
                    'doses_total': doses_total, 'doses_dia': avg,
                    'receita_periodo': receita_periodo,
                    'custo_insumo_periodo': custo_insumo_periodo,
                    'custo_copo_periodo':   custo_copo_periodo,
                    'custo_total_periodo':  custo_total_periodo,
                    'margem_periodo':       margem_periodo,
                    'receita_dia':          receita_dia,
                    'custo_insumo_dia':     custo_insumo_dia,
                    'custo_copo_dia':       custo_copo_dia,
                    'custo_total_dia':      custo_total_dia,
                    'margem_dia':           margem_dia,
                    'margem_pct':           margem_pct,
                })
                totais['receita_periodo']      += receita_periodo
                totais['custo_insumo_periodo'] += custo_insumo_periodo
                totais['custo_copo_periodo']   += custo_copo_periodo
                totais['custo_total_periodo']  += custo_total_periodo
                totais['margem_periodo']       += margem_periodo
                totais['receita_dia']          += receita_dia
                totais['custo_insumo_dia']     += custo_insumo_dia
                totais['custo_copo_dia']       += custo_copo_dia
                totais['custo_total_dia']      += custo_total_dia
                totais['margem_dia']           += margem_dia
            t = totais
            t['margem_pct'] = (t['margem_periodo'] / t['receita_periodo'] * 100) if t['receita_periodo'] > 0 else 0
            return rows, totais

        maquinas_dados = []
        total_consolidado = {col: 0 for col, _ in NESTLE_BEBIDAS}
        receita_consolidada = {col: 0.0 for col, _ in NESTLE_BEBIDAS}
        n_dias_max = 0
        for mid in maquina_ids:
            rows_m = rows_por_maquina.get(mid, [])
            dias_m = _deltas_maquina(rows_m)
            total_m, n_m, receita_m = _stats(dias_m, filtro_de, filtro_ate, mid)
            fin_rows, fin_totais = _financeiro(total_m, n_m, receita_m)
            maquinas_dados.append({
                'maquina': maquinas_info.get(mid, {}),
                'n_dias': n_m,
                'rows': fin_rows,
                'totais': fin_totais,
            })
            for col, _ in NESTLE_BEBIDAS:
                total_consolidado[col] += total_m.get(col, 0)
                receita_consolidada[col] += receita_m.get(col, 0)
            if n_m > n_dias_max:
                n_dias_max = n_m

        fin_rows_c, fin_totais_c = _financeiro(total_consolidado, n_dias_max, receita_consolidada)

        # Datas para o filtro
        todas_datas = sorted({r['data'] for r in all_rows})
        resultado[pdv_key] = {
            'info': pdv_info,
            'maquinas': maquinas_dados,
            'consolidado': {'n_dias': n_dias_max, 'rows': fin_rows_c, 'totais': fin_totais_c},
            'data_min': todas_datas[0] if todas_datas else '',
            'data_max': todas_datas[-1] if todas_datas else '',
        }

    todas = [v['data_min'] for v in resultado.values() if v['data_min']]
    todas_max = [v['data_max'] for v in resultado.values() if v['data_max']]
    data_min = min(todas) if todas else ''
    data_max = max(todas_max) if todas_max else ''

    db.close()
    return render_template('cafe_financeiro.html',
                           resultado=resultado,
                           filtro_de=filtro_de, filtro_ate=filtro_ate,
                           data_min=data_min, data_max=data_max)


@app.route('/cafe/projecao')
def cafe_projecao():
    db = get_db()

    def _deltas_maquina(rows_maq):
        prev = {col: None for col, _ in NESTLE_BEBIDAS}
        dias = {}
        for r in sorted(rows_maq, key=lambda x: x['data']):
            d_row = {}
            for col, _ in NESTLE_BEBIDAS:
                v, p = r[col], prev[col]
                if v is not None and p is not None:
                    d = v - p
                    d_row[col] = d if d >= 0 else 0
                else:
                    d_row[col] = 0
                if v is not None:
                    prev[col] = v
            dias[r['data']] = d_row
        return dias

    def _stats(dias_dict):
        total = {col: 0 for col, _ in NESTLE_BEBIDAS}
        n = 0
        for d_row in dias_dict.values():
            if sum(d_row.values()) == 0:
                continue
            n += 1
            for col, _ in NESTLE_BEBIDAS:
                total[col] += d_row.get(col, 0)
        return total, n

    # Índices rápidos
    insumo_map  = {i['nome']: i for i in CAFE_FICHA_INSUMOS}
    comp_map    = {item['col']: item['insumos'] for item in CAFE_FICHA_COMPOSICAO}

    resultado   = {}
    consolidado = {i['nome']: 0.0 for i in CAFE_FICHA_INSUMOS}  # g/semana total

    for pdv_key, pdv_info in CAFE_PDVS.items():
        maquina_ids = pdv_info['maquinas']
        ph = ','.join('?' * len(maquina_ids))
        rows_all = db.execute(
            f'SELECT l.* FROM cafe_leituras_calc l '
            f'JOIN cafe_maquinas m ON l.maquina_id = m.id '
            f'WHERE l.maquina_id IN ({ph}) AND m.tipo != "bbc"',
            maquina_ids,
        ).fetchall()

        rows_por_maquina = {}
        for r in rows_all:
            rows_por_maquina.setdefault(r['maquina_id'], []).append(r)

        total_doses = {col: 0 for col, _ in NESTLE_BEBIDAS}
        n_dias_max  = 0
        for mid in maquina_ids:
            dias_m = _deltas_maquina(rows_por_maquina.get(mid, []))
            tm, nm = _stats(dias_m)
            for col in total_doses:
                total_doses[col] += tm.get(col, 0)
            n_dias_max = max(n_dias_max, nm)

        if n_dias_max == 0:
            continue

        avg_dia = {col: total_doses[col] / n_dias_max for col in total_doses}

        # Insumo → g/dia acumulado para este PDV
        insumos_pdv = {}
        for col, _ in NESTLE_BEBIDAS:
            avg = avg_dia.get(col, 0)
            if avg == 0:
                continue
            for ins in comp_map.get(col, []):
                nome = ins['nome']
                g_dia = avg * ins['gram']
                insumos_pdv.setdefault(nome, 0.0)
                insumos_pdv[nome] += g_dia

        # Enriquece com g/semana e PCT/semana
        linhas = []
        for nome, g_dia in sorted(insumos_pdv.items()):
            info  = insumo_map.get(nome, {})
            pct_g = (info.get('tam_kg', 1.0)) * 1000
            g_sem = g_dia * 7
            rs_pct = info.get('rs_cx', 0) / max(info.get('pct_cx', 1), 1)
            pct_c = math.ceil(g_sem / pct_g)
            linhas.append({
                'nome':        nome,
                'tam_kg':      info.get('tam_kg', 1.0),
                'g_dia':       g_dia,
                'g_semana':    g_sem,
                'pct_raw':     g_sem / pct_g,
                'pct_ceil':    pct_c,
                'valor_total': pct_c * rs_pct,
            })
            consolidado[nome] = consolidado.get(nome, 0.0) + g_sem

        resultado[pdv_key] = {
            'info':    pdv_info,
            'n_dias':  n_dias_max,
            'linhas':  linhas,
            'avg_dia': avg_dia,
        }

    # Consolida todos os PDVs
    consolidado_linhas = []
    for nome, g_sem in sorted(consolidado.items()):
        if g_sem == 0:
            continue
        info  = insumo_map.get(nome, {})
        pct_g = info.get('tam_kg', 1.0) * 1000
        rs_pct = info.get('rs_cx', 0) / max(info.get('pct_cx', 1), 1)
        pct_c = math.ceil(g_sem / pct_g)
        consolidado_linhas.append({
            'nome':        nome,
            'tam_kg':      info.get('tam_kg', 1.0),
            'g_semana':    g_sem,
            'pct_raw':     g_sem / pct_g,
            'pct_ceil':    pct_c,
            'valor_total': pct_c * rs_pct,
        })

    total_valor = sum(l['valor_total'] for l in consolidado_linhas)

    db.close()
    return render_template('cafe_projecao.html',
                           resultado=resultado,
                           consolidado=consolidado_linhas,
                           total_valor=total_valor)

# ─── Consolidado por PDV ─────────────────────────────────────────────────────
CONSOLIDADO_PATH = r'C:\Users\Selectus\Desktop\Consolidado por PDV.xlsx'
_consolidado_sheets_cache = None
_consolidado_mtime_cache  = None
_consolidado_color_cache  = {}   # sheet_name → {mtime, rows, total_rows, total_cols}

# Abas que devem preservar as cores do Excel
COLORED_SHEETS = {'Alerta Sem Venda', 'Dashboard Alertas'}

def _get_sheet_names():
    global _consolidado_sheets_cache, _consolidado_mtime_cache
    try:
        mtime = os.path.getmtime(CONSOLIDADO_PATH)
        if _consolidado_sheets_cache is None or mtime != _consolidado_mtime_cache:
            import openpyxl
            wb = openpyxl.load_workbook(CONSOLIDADO_PATH, read_only=True)
            _consolidado_sheets_cache = wb.sheetnames
            _consolidado_mtime_cache  = mtime
            wb.close()
    except Exception:
        _consolidado_sheets_cache = []
    return _consolidado_sheets_cache or []

def _rgb_to_css(rgb):
    """Converte 'FFB71C1C' → '#B71C1C'. Retorna None se transparente."""
    if not rgb or len(rgb) < 8 or rgb[:2] == '00':
        return None
    return '#' + rgb[2:]

def _read_sheet_with_colors(sheet_name, max_rows=700):
    global _consolidado_color_cache
    try:
        mtime = os.path.getmtime(CONSOLIDADO_PATH)
    except Exception:
        mtime = 0

    cached = _consolidado_color_cache.get(sheet_name)
    if cached and cached['mtime'] == mtime:
        return cached['rows'], cached['total_rows'], cached['total_cols']

    import openpyxl
    wb = openpyxl.load_workbook(CONSOLIDADO_PATH, data_only=True)
    ws = wb[sheet_name]
    total_rows = ws.max_row or 0
    total_cols = ws.max_column or 0

    result_rows = []
    max_used_col = 0

    for r_idx, row in enumerate(ws.iter_rows(max_row=max_rows)):
        row_data = []
        has_content = False
        for c_idx, cell in enumerate(row):
            v = cell.value
            bg = fg = None
            bold = False
            try:
                if cell.fill and cell.fill.fgColor and cell.fill.fgColor.type == 'rgb':
                    bg = _rgb_to_css(cell.fill.fgColor.rgb)
            except Exception:
                pass
            try:
                if cell.font:
                    if cell.font.color and cell.font.color.type == 'rgb':
                        fg = _rgb_to_css(cell.font.color.rgb)
                    bold = bool(cell.font.bold)
            except Exception:
                pass

            cell_v = str(v).replace('\n', ' ') if v is not None else ''
            row_data.append({'v': cell_v, 'bg': bg, 'fg': fg, 'b': bold})
            if cell_v or bg:
                has_content = True
                max_used_col = max(max_used_col, c_idx + 1)

        if has_content:
            result_rows.append(row_data)

    # Corta colunas vazias no final
    if max_used_col:
        result_rows = [r[:max_used_col] for r in result_rows]

    wb.close()
    _consolidado_color_cache[sheet_name] = {
        'mtime': mtime, 'rows': result_rows,
        'total_rows': total_rows, 'total_cols': total_cols,
    }
    return result_rows, total_rows, total_cols

def _read_sheet(sheet_name, max_rows=500, max_cols=60):
    try:
        df = pd.read_excel(CONSOLIDADO_PATH, sheet_name=sheet_name,
                           header=0, nrows=max_rows + 1, engine='openpyxl')
        df = df.dropna(how='all', axis=0).dropna(how='all', axis=1).reset_index(drop=True)
        total_rows = len(df)
        total_cols = len(df.columns)
        truncated_cols = total_cols > max_cols
        if truncated_cols:
            df = df.iloc[:, :max_cols]
        cols = [str(c) for c in df.columns]
        rows = []
        for _, row in df.iterrows():
            cells = []
            for v in row:
                try:
                    if pd.isna(v):
                        cells.append('')
                        continue
                except Exception:
                    pass
                if isinstance(v, float) and v == int(v):
                    cells.append(str(int(v)))
                else:
                    cells.append(str(v))
            rows.append(cells)
        return cols, rows, total_rows, total_cols, truncated_cols
    except Exception as e:
        return [], [], 0, 0, False

@app.route('/consolidado')
def consolidado():
    sheet_names = _get_sheet_names()
    return render_template('consolidado.html', sheet_names=sheet_names)

@app.route('/consolidado/aba')
def consolidado_aba():
    sheet_names = _get_sheet_names()
    name = request.args.get('nome', '')
    if name not in sheet_names:
        return jsonify({'error': 'Aba não encontrada'}), 404

    if name in COLORED_SHEETS:
        rows, total_rows, total_cols = _read_sheet_with_colors(name)
        return jsonify({
            'nome': name, 'has_colors': True,
            'rows': rows,
            'total_rows': total_rows, 'total_cols': total_cols,
            'shown_rows': len(rows), 'cols': [], 'truncated_cols': False,
        })

    cols, rows, total_rows, total_cols, trunc_cols = _read_sheet(name)
    return jsonify({
        'nome': name, 'has_colors': False,
        'cols': cols, 'rows': rows,
        'total_rows': total_rows, 'total_cols': total_cols,
        'truncated_cols': trunc_cols, 'shown_rows': len(rows),
    })

# ─────────────── CAFÉ — ESTOQUE ──────────────────────────────────────────────

def _init_estoque_tables(db):
    db.execute('''CREATE TABLE IF NOT EXISTS cafe_estoque_entradas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data TEXT NOT NULL,
        origem TEXT NOT NULL DEFAULT 'Fornecedor',
        local TEXT NOT NULL DEFAULT 'Central',
        insumo TEXT NOT NULL,
        qtd_kg REAL NOT NULL,
        obs TEXT,
        criado_em TEXT DEFAULT (datetime('now'))
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS cafe_estoque_contagens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data TEXT NOT NULL,
        local TEXT NOT NULL,
        insumo TEXT NOT NULL,
        qtd_kg REAL NOT NULL,
        obs TEXT,
        criado_em TEXT DEFAULT (datetime('now'))
    )''')
    db.commit()


def _calc_estoque_status(db):
    """Retorna status de estoque por insumo: estimado, variância, alerta."""
    hoje = date.today().isoformat()
    resultado = {}
    for ins in CAFE_FICHA_INSUMOS:
        nome = ins['nome']
        tam_kg = ins['tam_kg']

        # Última contagem como âncora (qualquer local, mais recente)
        ult = db.execute(
            "SELECT * FROM cafe_estoque_contagens WHERE insumo=? ORDER BY data DESC, id DESC LIMIT 1",
            (nome,)
        ).fetchone()
        desde = ult['data'] if ult else '2020-01-01'
        base_kg = float(ult['qtd_kg']) if ult else 0.0

        # Apenas compras de fornecedor adicionam ao estoque global (transferências são movimento interno)
        entradas_kg = db.execute(
            "SELECT COALESCE(SUM(qtd_kg),0) FROM cafe_estoque_entradas WHERE insumo=? AND data>=? AND (origem='Fornecedor' OR origem IS NULL)",
            (nome, desde)
        ).fetchone()[0] or 0.0

        # Consumo calculado desde a âncora (todos PDVs)
        consumo_kg = sum(
            _consumo_insumos_periodo(db, pdv, desde, hoje).get(nome, 0.0)
            for pdv in CAFE_LOCAIS_PDV
        )

        estimado_kg  = base_kg + entradas_kg - consumo_kg
        estimado_pct = estimado_kg / tam_kg if tam_kg else 0.0

        # Variância entre as duas contagens mais recentes
        variancia_pct = None
        pen = db.execute(
            "SELECT * FROM cafe_estoque_contagens WHERE insumo=? ORDER BY data DESC, id DESC LIMIT 1 OFFSET 1",
            (nome,)
        ).fetchone()
        if ult and pen:
            desde_p = pen['data']
            ate_p   = ult['data']
            base_p  = float(pen['qtd_kg'])
            ent_p   = db.execute(
                "SELECT COALESCE(SUM(qtd_kg),0) FROM cafe_estoque_entradas WHERE insumo=? AND data>=? AND data<=? AND (origem='Fornecedor' OR origem IS NULL)",
                (nome, desde_p, ate_p)
            ).fetchone()[0] or 0.0
            cons_p  = sum(
                _consumo_insumos_periodo(db, pdv, desde_p, ate_p).get(nome, 0.0)
                for pdv in CAFE_LOCAIS_PDV
            )
            estimado_em_ult = base_p + ent_p - cons_p
            real_ult = float(ult['qtd_kg'])
            if real_ult > 0:
                variancia_pct = (estimado_em_ult - real_ult) / real_ult * 100

        # Contagens por local (mais recente de cada)
        conts_local = {}
        for local in CAFE_LOCAIS_TODOS:
            c = db.execute(
                "SELECT * FROM cafe_estoque_contagens WHERE insumo=? AND local=? ORDER BY data DESC LIMIT 1",
                (nome, local)
            ).fetchone()
            if c:
                conts_local[local] = c

        resultado[nome] = {
            'tam_kg':         tam_kg,
            'base_kg':        round(base_kg, 3),
            'desde':          desde,
            'local_ancora':   ult['local'] if ult else None,
            'entradas_kg':    round(entradas_kg, 3),
            'consumo_kg':     round(consumo_kg, 3),
            'estimado_kg':    round(estimado_kg, 3),
            'estimado_pct':   round(estimado_pct, 2),
            'variancia_pct':  round(variancia_pct, 1) if variancia_pct is not None else None,
            'alerta':         estimado_pct < CAFE_ALERTA_PCT,
            'atencao':        CAFE_ALERTA_PCT <= estimado_pct < CAFE_ATENCAO_PCT,
            'conts_local':    conts_local,
        }
    return resultado


def _calc_estoque_por_local(db):
    """Estoque estimado por local × insumo.
    Fórmula: última contagem do local + entradas para o local - saídas do local - consumo (PDVs).
    Se o local não tem contagem própria, usa a data da contagem mais antiga do sistema com base 0."""
    hoje = date.today().isoformat()
    # Data mínima global: primeira contagem registrada no sistema (zeragem)
    row_min = db.execute("SELECT MIN(data) FROM cafe_estoque_contagens").fetchone()
    data_inicio = row_min[0] if row_min and row_min[0] else hoje
    resultado = {}
    for local in CAFE_LOCAIS_TODOS:
        resultado[local] = {}
        for ins in CAFE_FICHA_INSUMOS:
            nome   = ins['nome']
            tam_kg = ins['tam_kg']
            # Âncora: última contagem física DESTE local (ou base zero desde o início do sistema)
            ult = db.execute(
                "SELECT * FROM cafe_estoque_contagens WHERE insumo=? AND local=? ORDER BY data DESC, id DESC LIMIT 1",
                (nome, local)
            ).fetchone()
            desde   = ult['data']  if ult else data_inicio
            base_kg = float(ult['qtd_kg']) if ult else 0.0
            # Entradas para este local (compras se for Central; transferências recebidas)
            ent_in = db.execute(
                "SELECT COALESCE(SUM(qtd_kg),0) FROM cafe_estoque_entradas WHERE insumo=? AND local=? AND data>=?",
                (nome, local, desde)
            ).fetchone()[0] or 0.0
            # Saídas deste local (transferências enviadas)
            sai_out = db.execute(
                "SELECT COALESCE(SUM(qtd_kg),0) FROM cafe_estoque_entradas WHERE insumo=? AND origem=? AND data>=?",
                (nome, local, desde)
            ).fetchone()[0] or 0.0
            # Consumo calculado pelas máquinas (apenas PDVs)
            consumo = 0.0
            if local in CAFE_LOCAIS_PDV:
                consumo = _consumo_insumos_periodo(db, local, desde, hoje).get(nome, 0.0)
            estimado_kg  = base_kg + ent_in - sai_out - consumo
            estimado_pct = estimado_kg / tam_kg if tam_kg else 0.0
            resultado[local][nome] = {
                'estimado_kg':  round(estimado_kg, 3),
                'estimado_pct': round(estimado_pct, 2),
                'desde': desde,
                'tem_contagem': ult is not None,
                'alerta':  estimado_pct < CAFE_ALERTA_PCT,
                'atencao': CAFE_ALERTA_PCT <= estimado_pct < CAFE_ATENCAO_PCT,
            }
    return resultado


@app.route('/cafe/estoque')
def cafe_estoque():
    db = get_db()
    _init_estoque_tables(db)
    hoje = date.today().isoformat()
    status           = _calc_estoque_status(db)
    estoque_por_local = _calc_estoque_por_local(db)
    entradas  = db.execute("SELECT * FROM cafe_estoque_entradas ORDER BY data DESC, id DESC LIMIT 60").fetchall()
    contagens = db.execute("SELECT * FROM cafe_estoque_contagens ORDER BY data DESC, id DESC LIMIT 60").fetchall()
    db.close()
    return render_template('cafe_estoque.html',
        status=status, estoque_por_local=estoque_por_local,
        insumos=CAFE_FICHA_INSUMOS,
        locais=CAFE_LOCAIS_TODOS, hoje=hoje,
        entradas=entradas, contagens=contagens,
        alerta_pct=CAFE_ALERTA_PCT, atencao_pct=CAFE_ATENCAO_PCT,
    )


def _pct_para_kg(insumo, qtd_pct):
    """Converte pacotes (PCT) para kg usando o tam_kg da ficha de insumos."""
    info = next((i for i in CAFE_FICHA_INSUMOS if i['nome'] == insumo), None)
    tam_kg = info['tam_kg'] if info else 1.0
    return round(float(qtd_pct) * tam_kg, 4)


@app.route('/cafe/estoque/entrada', methods=['POST'])
def cafe_estoque_entrada():
    db = get_db()
    _init_estoque_tables(db)
    insumo = request.form['insumo']
    qtd_kg = _pct_para_kg(insumo, request.form['qtd_pct'])
    db.execute(
        "INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs) VALUES (?,?,?,?,?,?)",
        (request.form['data'], request.form.get('origem', 'Fornecedor'),
         request.form.get('local', 'Central'),
         insumo, qtd_kg, request.form.get('obs', ''))
    )
    db.commit(); db.close()
    return redirect(url_for('cafe_estoque'))


@app.route('/cafe/estoque/contagem', methods=['POST'])
def cafe_estoque_contagem():
    db = get_db()
    _init_estoque_tables(db)
    insumo = request.form['insumo']
    qtd_kg = _pct_para_kg(insumo, request.form['qtd_pct'])
    db.execute(
        "INSERT INTO cafe_estoque_contagens (data, local, insumo, qtd_kg, obs) VALUES (?,?,?,?,?)",
        (request.form['data'], request.form['local'],
         insumo, qtd_kg, request.form.get('obs', ''))
    )
    db.commit(); db.close()
    return redirect(url_for('cafe_estoque'))


@app.route('/cafe/estoque/del_entrada/<int:eid>', methods=['POST'])
def cafe_del_entrada(eid):
    db = get_db()
    db.execute("DELETE FROM cafe_estoque_entradas WHERE id=?", (eid,))
    db.commit(); db.close()
    return redirect(url_for('cafe_estoque'))


@app.route('/cafe/estoque/del_contagem/<int:cid>', methods=['POST'])
def cafe_del_contagem(cid):
    db = get_db()
    db.execute("DELETE FROM cafe_estoque_contagens WHERE id=?", (cid,))
    db.commit(); db.close()
    return redirect(url_for('cafe_estoque'))

# ─────────────── BASE COMPLETA — EXPORTAR / IMPORTAR ────────────────────────

@app.route('/sistema/exportar')
def sistema_exportar():
    from datetime import date as _date
    fname = f'selectus_base_{_date.today().isoformat()}.db'
    return send_file(DB, as_attachment=True, download_name=fname,
                     mimetype='application/octet-stream')


@app.route('/debug/embalagens')
def debug_embalagens():
    db = get_db()
    rows = db.execute('''SELECT nome, unidade_uso, unidade_compra,
                                fator_conversao, qtd_por_embalagem, unid_embalagem
                         FROM insumos ORDER BY nome LIMIT 50''').fetchall()
    db.close()
    lines = ['<pre style="font-family:monospace;font-size:12px">']
    lines.append(f'{"NOME":<45} {"UC":<10} {"UU":<6} {"FATOR":>10} {"QTD_EMB":>10} {"UEMB":<8}')
    lines.append('-'*100)
    for r in rows:
        fator = r['fator_conversao']
        qtd_e = r['qtd_por_embalagem']
        if qtd_e:
            pkg = f"1 {r['unidade_compra']} = {float(qtd_e):,.0f} {r['unid_embalagem'] or r['unidade_uso']}"
        elif fator and fator != 1:
            pkg = f"1 {r['unidade_compra']} = {float(fator):,.0f} {r['unidade_uso']}"
        else:
            pkg = '(sem info)'
        lines.append(f"{(r['nome'] or ''):<45} {(r['unidade_compra'] or ''):<10} {(r['unidade_uso'] or ''):<6} {(fator or 0):>10.1f} {(qtd_e or 0):>10.0f} → {pkg}")
    lines.append('</pre>')
    return '\n'.join(lines)


@app.route('/sistema/importar', methods=['POST'])
def sistema_importar():
    import sqlite3 as _sqlite3, shutil, tempfile
    if request.form.get('senha', '') != FLUXO_SENHA:
        flash('Senha incorreta. A base não foi substituída.', 'danger')
        return redirect(request.referrer or url_for('index'))
    f = request.files.get('arquivo')
    if not f:
        flash('Nenhum arquivo enviado.', 'danger')
        return redirect(request.referrer or url_for('index'))
    # Salva em temp e valida que é SQLite
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.db')
    f.save(tmp.name)
    tmp.close()
    try:
        test = _sqlite3.connect(tmp.name)
        test.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        test.close()
    except Exception as e:
        os.unlink(tmp.name)
        flash(f'Arquivo inválido: {e}', 'danger')
        return redirect(request.referrer or url_for('index'))
    try:
        bkp = _backup_db('antes_importar')
    except Exception as e:
        os.unlink(tmp.name)
        flash(f'Não consegui fazer o backup da base atual ({e}). Importação cancelada.', 'danger')
        return redirect(request.referrer or url_for('index'))
    shutil.copy2(tmp.name, DB)
    os.unlink(tmp.name)
    init_db()  # aplica tabelas/colunas novas caso o arquivo seja mais antigo
    extra = f' Backup da base anterior: {os.path.basename(bkp)}.' if bkp else ''
    flash('Base importada com sucesso! O sistema foi atualizado.' + extra, 'success')
    return redirect(url_for('index'))


@app.route('/sistema/info')
def sistema_info():
    bkps = []
    if os.path.isdir(BACKUP_DIR):
        bkps = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith('.db'))[-5:]
    return jsonify({
        'banco': DB,
        'persistente': DB_PERSISTENTE,
        'tamanho_kb': round(os.path.getsize(DB) / 1024) if os.path.exists(DB) else None,
        'ultimos_backups': bkps,
    })


# ─────────────── CAFÉ — EXPORTAR / IMPORTAR ──────────────────────────────────

@app.route('/cafe/exportar')
def cafe_exportar():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    db = get_db()
    _init_estoque_tables(db)

    wb = openpyxl.Workbook()

    # ── Aba 1: Leituras ──
    ws = wb.active
    ws.title = 'Leituras'
    maquinas = db.execute("SELECT * FROM cafe_maquinas ORDER BY id").fetchall()
    maq_map  = {m['id']: m['nome'] for m in maquinas}
    bebidas_cols = [col for col, _ in NESTLE_BEBIDAS]
    bebidas_nomes = [nome for _, nome in NESTLE_BEBIDAS]
    header = ['Máquina', 'PDV', 'Tipo', 'Data'] + bebidas_nomes
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='0F2540')
    rows_l = db.execute("SELECT l.*, m.nome as maq_nome, m.pdv, m.tipo FROM cafe_leituras l JOIN cafe_maquinas m ON l.maquina_id=m.id ORDER BY l.data DESC, l.maquina_id").fetchall()
    for r in rows_l:
        vals = [r[col] for col in bebidas_cols]
        ws.append([r['maq_nome'], r['pdv'], r['tipo'], r['data']] + vals)

    # ── Aba 2: Entradas (compras) ──
    ws2 = wb.create_sheet('Entradas')
    ws2.append(['ID', 'Data', 'Insumo', 'Origem', 'Local', 'Qtd (kg)', 'Obs'])
    for cell in ws2[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='375623')
    for r in db.execute("SELECT * FROM cafe_estoque_entradas ORDER BY data DESC").fetchall():
        ws2.append([r['id'], r['data'], r['insumo'], r['origem'], r['local'], r['qtd_kg'], r['obs'] or ''])

    # ── Aba 3: Contagens (inventários) ──
    ws3 = wb.create_sheet('Contagens')
    ws3.append(['ID', 'Data', 'Insumo', 'Local', 'Qtd (kg)'])
    for cell in ws3[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='4A235A')
    for r in db.execute("SELECT * FROM cafe_estoque_contagens ORDER BY data DESC").fetchall():
        ws3.append([r['id'], r['data'], r['insumo'], r['local'], r['qtd_kg']])

    db.close()
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    from datetime import date as _date
    fname = f'cafe_{_date.today().isoformat()}.xlsx'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/cafe/importar', methods=['POST'])
def cafe_importar():
    import openpyxl
    f = request.files.get('arquivo')
    if not f:
        flash('Nenhum arquivo enviado.', 'danger')
        return redirect(url_for('cafe_lista'))
    aba = request.form.get('aba', 'Tudo')
    wb = openpyxl.load_workbook(f, data_only=True)
    db = get_db()
    _init_estoque_tables(db)
    inseridos = 0

    abas_importar = {'Entradas', 'Contagens', 'Leituras'} if aba == 'Tudo' else {aba}

    if 'Entradas' in abas_importar and 'Entradas' in wb.sheetnames:
        for row in wb['Entradas'].iter_rows(min_row=2, values_only=True):
            _, data, insumo, origem, local, qtd_kg, obs = (list(row) + [None]*7)[:7]
            if not data or not insumo or qtd_kg is None: continue
            data = str(data)[:10]
            if not db.execute("SELECT id FROM cafe_estoque_entradas WHERE data=? AND insumo=? AND qtd_kg=?",
                              (data, insumo, float(qtd_kg))).fetchone():
                db.execute("INSERT INTO cafe_estoque_entradas (data, insumo, origem, local, qtd_kg, obs) VALUES (?,?,?,?,?,?)",
                           (data, insumo, origem or 'Fornecedor', local or 'Central', float(qtd_kg), obs or ''))
                inseridos += 1

    if 'Contagens' in abas_importar and 'Contagens' in wb.sheetnames:
        for row in wb['Contagens'].iter_rows(min_row=2, values_only=True):
            _, data, insumo, local, qtd_kg = (list(row) + [None]*5)[:5]
            if not data or not insumo or qtd_kg is None: continue
            data = str(data)[:10]
            if not db.execute("SELECT id FROM cafe_estoque_contagens WHERE data=? AND insumo=? AND local=?",
                              (data, insumo, local or 'Central')).fetchone():
                db.execute("INSERT INTO cafe_estoque_contagens (data, insumo, local, qtd_kg) VALUES (?,?,?,?)",
                           (data, insumo, local or 'Central', float(qtd_kg)))
                inseridos += 1

    if 'Leituras' in abas_importar and 'Leituras' in wb.sheetnames:
        COLS_L = ['expresso','curto','duplo','americano','capuccino','cafe_leite',
                  'cafe_leite_curto','achoc_kitkat','capp_alpino','achoc_alpino','mocaccino_2f','achoc_2f']
        maq_map = {(r['nome'], r['pdv']): r['id']
                   for r in db.execute("SELECT id, nome, pdv FROM cafe_maquinas").fetchall()}
        for row in wb['Leituras'].iter_rows(min_row=2, values_only=True):
            cells = list(row) + [None]*16
            maq_nome, pdv, tipo, data_str = cells[0], cells[1], cells[2], cells[3]
            vals = cells[4:16]
            if not maq_nome or not data_str: continue
            data_str = str(data_str)[:10]
            mid = maq_map.get((maq_nome, pdv))
            if not mid: continue
            if not db.execute("SELECT id FROM cafe_leituras WHERE maquina_id=? AND data=?", (mid, data_str)).fetchone():
                cols_sql = ', '.join(COLS_L)
                ph = ', '.join(['?']*12)
                db.execute(f"INSERT INTO cafe_leituras (maquina_id, data, {cols_sql}) VALUES (?,?,{ph})",
                           [mid, data_str] + [int(v) if v is not None else None for v in vals])
                inseridos += 1

    db.commit(); db.close()
    flash(f'{inseridos} registro(s) importado(s) com sucesso.', 'success' if inseridos else 'info')
    return redirect(url_for('cafe_estoque'))


# ─────────────────────────────────────────────────────────────────────────────
# DESCARTES
# ─────────────────────────────────────────────────────────────────────────────

PDVS_DESCARTE = ['Amaro', 'Portugues', 'Izabel', 'Agnus', 'Cris']

@app.route('/descartes')
def descartes_lista():
    db = get_db()
    hoje = date.today().isoformat()

    data_ini = request.args.get('data_ini', '')
    data_fim = request.args.get('data_fim', '')
    local    = request.args.get('local', '')
    lote_f   = request.args.get('lote', '').strip().upper()

    filtro = {'data_ini': data_ini, 'data_fim': data_fim, 'local': local, 'lote': lote_f}

    sql  = "SELECT * FROM descartes WHERE 1=1"
    args = []
    if data_ini:
        sql += " AND data >= ?"; args.append(data_ini)
    if data_fim:
        sql += " AND data <= ?"; args.append(data_fim)
    if local:
        sql += " AND local = ?"; args.append(local)
    if lote_f:
        sql += " AND UPPER(lote) = ?"; args.append(lote_f)
    sql += " ORDER BY data DESC, id DESC"

    rows = [dict(r) for r in db.execute(sql, args).fetchall()]

    # totais por PDV
    totais = {}
    for r in rows:
        totais[r['local']] = totais.get(r['local'], 0) + r['qtd_descartada']

    # autocomplete: nomes de produtos já cadastrados
    nomes_auto = sorted({r['nome'] for r in db.execute("SELECT nome FROM produtos WHERE ativo=1").fetchall()})

    # mapeamento PDV → coluna env_* em registro_itens
    PDV_ENV = {
        'Amaro':    'env_amaro',
        'Portugues':'env_portugues',
        'Izabel':   'env_izabel',
        'Agnus':    'env_agnus',
        'Cris':     'env_cris',
    }

    # pivot por data+lote: produto × PDV com env por PDV
    pivot_sql = """
        SELECT d.data, d.lote, d.produto, d.local AS pdv,
               SUM(d.qtd_descartada) AS qtd,
               MAX(ri.env_amaro)    AS env_amaro,
               MAX(ri.env_portugues) AS env_portugues,
               MAX(ri.env_izabel)   AS env_izabel,
               MAX(ri.env_agnus)    AS env_agnus,
               MAX(ri.env_cris)     AS env_cris
        FROM descartes d
        LEFT JOIN registro_itens ri ON d.registro_item_id = ri.id
        WHERE 1=1
    """
    pivot_args = []
    if data_ini:
        pivot_sql += " AND d.data >= ?"; pivot_args.append(data_ini)
    if data_fim:
        pivot_sql += " AND d.data <= ?"; pivot_args.append(data_fim)
    if local:
        pivot_sql += " AND d.local = ?"; pivot_args.append(local)
    if lote_f:
        pivot_sql += " AND UPPER(d.lote) = ?"; pivot_args.append(lote_f)
    pivot_sql += " GROUP BY d.data, d.lote, d.produto, d.local ORDER BY d.data DESC, d.lote, d.produto"
    pivot_rows = db.execute(pivot_sql, pivot_args).fetchall()

    pivot_pdvs = PDVS_DESCARTE

    import re as _re
    def _norm_prod(s):
        s = _re.sub(r'\s*-\s*N\b', '', s, flags=_re.IGNORECASE)
        s = _re.sub(r'\s*-\s*150G\b', '', s, flags=_re.IGNORECASE)
        return s.strip()

    # group: {(data,lote): {produto: {'env': {pdv:N}, 'desc': {pdv:N}}}}
    from collections import OrderedDict
    dates_pivot = OrderedDict()
    for r in pivot_rows:
        key = (r['data'], r['lote'] or '')
        prod_map = dates_pivot.setdefault(key, {})
        nome = _norm_prod(r['produto'])
        entry = prod_map.setdefault(nome, {'env': {}, 'desc': {}})
        # env por PDV (mesmo valor para todas as linhas do mesmo produto+lote)
        for pdv, col in PDV_ENV.items():
            v = r[col]
            if v and v > entry['env'].get(pdv, 0):
                entry['env'][pdv] = v
        # desc acumulado por PDV
        entry['desc'][r['pdv']] = entry['desc'].get(r['pdv'], 0) + r['qtd']

    pivot_by_date = []
    for (d, lote), prod_map in dates_pivot.items():
        tbl = []
        for prod, data in sorted(prod_map.items()):
            env  = data['env']
            desc = data['desc']
            total_env  = sum(env.values())
            total_desc = sum(desc.values())
            tbl.append({
                'produto':     prod,
                'env':         env,
                'desc':        desc,
                'total_env':   total_env,
                'total_desc':  total_desc,
            })
        col_desc_totals = {pdv: sum(r['desc'].get(pdv, 0) for r in tbl) for pdv in pivot_pdvs}
        col_env_totals  = {pdv: sum(r['env'].get(pdv, 0)  for r in tbl) for pdv in pivot_pdvs}
        pivot_by_date.append({
            'data': d,
            'lote': lote,
            'table': tbl,
            'col_desc_totals': col_desc_totals,
            'col_env_totals':  col_env_totals,
            'grand_desc':  sum(col_desc_totals.values()),
            'grand_env':   sum(col_env_totals.values()),
        })

    comp_map = {}
    comparativo = []

    db.close()
    return render_template('descartes.html',
                           rows=rows, filtro=filtro, pdvs=PDVS_DESCARTE,
                           nomes_auto=nomes_auto, hoje=hoje,
                           totais=totais, comparativo=comparativo,
                           comp_map=comp_map,
                           pivot_by_date=pivot_by_date, pivot_pdvs=pivot_pdvs)


@app.route('/descartes/novo', methods=['POST'])
def descartes_novo():
    db = get_db()
    data         = request.form.get('data', '')
    local        = request.form.get('local', '')
    produto      = request.form.get('produto', '').strip()
    qtd          = int(request.form.get('qtd_descartada', 0) or 0)
    lote         = request.form.get('lote', '').strip() or None

    if data and local and produto and qtd > 0:
        db.execute(
            "INSERT INTO descartes (data, local, produto, qtd_descartada, lote) VALUES (?,?,?,?,?)",
            (data, local, produto, qtd, lote)
        )
        db.commit()
        flash('Descarte registrado.', 'success')
    else:
        flash('Preencha todos os campos obrigatórios.', 'warning')
    db.close()

    filtro_data_ini = request.form.get('filtro_data_ini', '')
    filtro_data_fim = request.form.get('filtro_data_fim', '')
    filtro_local    = request.form.get('filtro_local', '')
    return redirect(url_for('descartes_lista',
                            data_ini=filtro_data_ini,
                            data_fim=filtro_data_fim,
                            local=filtro_local))


@app.route('/descartes/excluir/<int:id>', methods=['POST'])
def descartes_excluir(id):
    db = get_db()
    db.execute("DELETE FROM descartes WHERE id=?", (id,))
    db.commit()
    db.close()
    flash('Descarte excluído.', 'info')
    return redirect(url_for('descartes_lista'))


# ── Fluxo: Clientes ──────────────────────────────────────────────────────────

@app.route('/fluxo-caixa/clientes', methods=['GET', 'POST'])
def fluxo_clientes():
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    db = get_db()
    if request.method == 'POST':
        acao = request.form.get('acao')
        if acao == 'add':
            nome = request.form.get('nome', '').strip()
            if nome:
                db.execute('INSERT INTO fluxo_clientes (nome) VALUES (?)', (nome,))
                db.commit()
        elif acao == 'toggle':
            db.execute('UPDATE fluxo_clientes SET ativo=1-ativo WHERE id=?', (request.form.get('id'),))
            db.commit()
        elif acao == 'excluir':
            db.execute('DELETE FROM fluxo_clientes WHERE id=?', (request.form.get('id'),))
            db.commit()
        db.close()
        return redirect(url_for('fluxo_clientes'))
    clientes = db.execute('SELECT * FROM fluxo_clientes ORDER BY nome COLLATE NOCASE').fetchall()
    db.close()
    return render_template('fluxo_clientes.html', clientes=clientes)

# ── Fluxo: Categorias ────────────────────────────────────────────────────────

@app.route('/fluxo-caixa/categorias', methods=['GET', 'POST'])
def fluxo_categorias():
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    db = get_db()
    if request.method == 'POST':
        acao = request.form.get('acao')
        if acao == 'add':
            nome = request.form.get('nome', '').strip()
            tipo = request.form.get('tipo', 'custo')
            if nome and tipo in ('custo', 'despesa'):
                db.execute('INSERT INTO fluxo_categorias (tipo, nome) VALUES (?,?)', (tipo, nome))
                db.commit()
        elif acao == 'toggle':
            db.execute('UPDATE fluxo_categorias SET ativo=1-ativo WHERE id=?', (request.form.get('id'),))
            db.commit()
        elif acao == 'excluir':
            db.execute('DELETE FROM fluxo_categorias WHERE id=?', (request.form.get('id'),))
            db.commit()
        db.close()
        return redirect(url_for('fluxo_categorias'))
    categorias = db.execute("SELECT * FROM fluxo_categorias ORDER BY tipo, nome COLLATE NOCASE").fetchall()
    db.close()
    return render_template('fluxo_categorias.html', categorias=categorias)

# ── Fluxo: Lançar Saída (Custo/Despesa) ──────────────────────────────────────

@app.route('/fluxo-caixa/saida', methods=['POST'])
def fluxo_saida_add():
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    data  = request.form.get('data')
    desc  = request.form.get('descricao', '').strip()
    valor = request.form.get('valor', '').replace(',', '.')
    cat_id = request.form.get('categoria_id') or None
    try:
        valor = float(valor)
    except ValueError:
        flash('Valor inválido.', 'danger')
        return redirect(url_for('fluxo_caixa') + '#saidas')
    db = get_db()
    db.execute('INSERT INTO fluxo_saidas (data, descricao, valor, categoria_id) VALUES (?,?,?,?)',
               (data, desc, valor, cat_id))
    db.commit()
    db.close()
    flash('Lançamento registrado.', 'success')
    return redirect(url_for('fluxo_caixa') + '#saidas')

@app.route('/fluxo-caixa/saida/<int:id>/excluir', methods=['POST'])
def fluxo_saida_excluir(id):
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    db = get_db()
    db.execute('DELETE FROM fluxo_saidas WHERE id=?', (id,))
    db.commit()
    db.close()
    return redirect(url_for('fluxo_caixa') + '#saidas')

# ── Data prevista de pagamento (EP) ──────────────────────────────────────────

@app.route('/entrada-produtos/<int:id>/prevista', methods=['POST'])
def ep_set_prevista(id):
    data = request.form.get('data_prevista_pgto') or None
    db = get_db()
    db.execute('UPDATE ep_lancamentos SET data_prevista_pgto=? WHERE id=?', (data, id))
    db.commit()
    db.close()
    return redirect(url_for('ep_lista'))

# ── Fluxo de Caixa ───────────────────────────────────────────────────────────

@app.route('/fluxo-caixa/login', methods=['POST'])
def fluxo_login():
    from flask import session
    senha = request.form.get('senha', '')
    if senha == FLUXO_SENHA:
        session['fluxo_auth'] = True
        return redirect(url_for('fluxo_caixa'))
    flash('Senha incorreta.', 'danger')
    return redirect(url_for('fluxo_caixa'))

@app.route('/fluxo-caixa/logout', methods=['POST'])
def fluxo_logout():
    from flask import session
    session.pop('fluxo_auth', None)
    return redirect(url_for('index'))

@app.route('/fluxo-caixa/entrada', methods=['POST'])
def fluxo_entrada_add():
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    data  = request.form.get('data')
    desc  = request.form.get('descricao', '').strip()
    valor = request.form.get('valor', '').replace(',', '.')
    try:
        valor = float(valor)
    except ValueError:
        flash('Valor inválido.', 'danger')
        return redirect(url_for('fluxo_caixa'))
    cliente_id = request.form.get('cliente_id') or None
    db = get_db()
    db.execute('INSERT INTO fluxo_entradas (data, descricao, valor, cliente_id) VALUES (?,?,?,?)',
               (data, desc, valor, cliente_id))
    db.commit()
    db.close()
    flash('Entrada registrada.', 'success')
    return redirect(url_for('fluxo_caixa') + '#matriz')

@app.route('/fluxo-caixa/entrada/<int:id>/excluir', methods=['POST'])
def fluxo_entrada_excluir(id):
    from flask import session
    if not session.get('fluxo_auth'):
        return redirect(url_for('fluxo_caixa'))
    db = get_db()
    db.execute('DELETE FROM fluxo_entradas WHERE id=?', (id,))
    db.commit()
    db.close()
    return redirect(url_for('fluxo_caixa') + '#matriz')

@app.route('/fluxo-caixa')
def fluxo_caixa():
    from flask import session
    from datetime import date as _date
    from collections import defaultdict
    autenticado = session.get('fluxo_auth', False)
    if not autenticado:
        return render_template('fluxo_login.html')

    db = get_db()
    # garante tabelas/colunas mesmo em DB importado sem migrações
    for sql in [
        'ALTER TABLE ep_lancamentos ADD COLUMN data_prevista_pgto TEXT',
        'ALTER TABLE ep_fornecedores ADD COLUMN tipo TEXT DEFAULT \'custo\'',
        'CREATE TABLE IF NOT EXISTS fluxo_clientes (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, ativo INTEGER NOT NULL DEFAULT 1)',
        'CREATE TABLE IF NOT EXISTS fluxo_entradas (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, descricao TEXT, valor REAL NOT NULL, criado_em TEXT DEFAULT (datetime(\'now\',\'localtime\')))',
        'ALTER TABLE fluxo_entradas ADD COLUMN cliente_id INTEGER REFERENCES fluxo_clientes(id)',
        'CREATE TABLE IF NOT EXISTS fluxo_categorias (id INTEGER PRIMARY KEY AUTOINCREMENT, tipo TEXT NOT NULL CHECK(tipo IN (\'custo\',\'despesa\')), nome TEXT NOT NULL, ativo INTEGER NOT NULL DEFAULT 1)',
        'CREATE TABLE IF NOT EXISTS fluxo_saidas (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, descricao TEXT, valor REAL NOT NULL, categoria_id INTEGER REFERENCES fluxo_categorias(id), criado_em TEXT DEFAULT (datetime(\'now\',\'localtime\')))',
    ]:
        try:
            db.execute(sql); db.commit()
        except Exception:
            pass
    # clientes padrão
    for nome in ['Cris', 'Amaro', 'Izabel', 'Portugues']:
        if not db.execute('SELECT 1 FROM fluxo_clientes WHERE nome=?', (nome,)).fetchone():
            db.execute('INSERT INTO fluxo_clientes (nome) VALUES (?)', (nome,))
    db.commit()

    hoje = str(_date.today())

    rows = db.execute('''
        SELECT l.*, f.nome AS fornecedor_nome
        FROM ep_lancamentos l
        JOIN ep_fornecedores f ON f.id = l.fornecedor_id
        ORDER BY l.data_entrada DESC, l.id DESC
    ''').fetchall()
    lancamentos = [{**dict(r), 'data_prevista_pgto': dict(r).get('data_prevista_pgto')} for r in rows]

    total_geral    = sum(l['valor'] for l in lancamentos)
    total_pago     = sum(l['valor'] for l in lancamentos if l['pago'])
    total_pendente = sum(l['valor'] for l in lancamentos if not l['pago'])
    total_vencido  = sum(l['valor'] for l in lancamentos
                         if not l['pago'] and l['tipo_pagamento'] == 'prazo'
                         and l['data_vencimento'] and l['data_vencimento'] < hoje
                         and not l['data_prevista_pgto'])

    # ── Matriz de fluxo ──────────────────────────────────────────────────────
    saidas = defaultdict(lambda: defaultdict(float))
    datas_set = set()
    for l in lancamentos:
        if l['pago']:
            continue
        data_ef = l['data_prevista_pgto'] or l['data_vencimento']
        if not data_ef:
            continue
        saidas[l['fornecedor_nome']][data_ef] += l['valor']
        datas_set.add(data_ef)

    entradas_db = db.execute('''
        SELECT e.*, c.nome AS cliente_nome
        FROM fluxo_entradas e
        LEFT JOIN fluxo_clientes c ON c.id = e.cliente_id
        ORDER BY e.data, e.id
    ''').fetchall()
    entradas_por_data = defaultdict(float)
    for e in entradas_db:
        datas_set.add(e['data'])
        entradas_por_data[e['data']] += e['valor']

    # saídas (custos e despesas)
    saidas_db = db.execute('''
        SELECT s.*, cat.nome AS cat_nome, cat.tipo AS cat_tipo
        FROM fluxo_saidas s
        LEFT JOIN fluxo_categorias cat ON cat.id = s.categoria_id
        ORDER BY s.data DESC, s.id DESC
    ''').fetchall()

    # agrupamento por categoria
    from collections import OrderedDict
    grupos = OrderedDict()  # {(tipo, cat_nome): [rows]}
    saidas_cat_matriz = defaultdict(lambda: defaultdict(float))   # {cat_label: {data: valor}}
    saidas_item_matriz = {}   # {cat_label: {desc: {data: valor}}}
    for s in saidas_db:
        key = (s['cat_tipo'] or 'custo', s['cat_nome'] or 'Sem categoria')
        grupos.setdefault(key, []).append(s)
        cat_label = s['cat_nome'] or 'Sem categoria'
        desc = s['descricao'] or '(sem descrição)'
        saidas_cat_matriz[cat_label][s['data']] += s['valor']
        saidas_item_matriz.setdefault(cat_label, {}).setdefault(desc, {})
        saidas_item_matriz[cat_label][desc][s['data']] = saidas_item_matriz[cat_label][desc].get(s['data'], 0) + s['valor']
        datas_set.add(s['data'])
    totais_grupo = {k: sum(r['valor'] for r in v) for k, v in grupos.items()}
    total_custos   = sum(r['valor'] for r in saidas_db if r['cat_tipo'] == 'custo')
    total_despesas = sum(r['valor'] for r in saidas_db if r['cat_tipo'] == 'despesa')

    clientes   = db.execute('SELECT * FROM fluxo_clientes WHERE ativo=1 ORDER BY nome COLLATE NOCASE').fetchall()
    categorias = db.execute("SELECT * FROM fluxo_categorias WHERE ativo=1 ORDER BY tipo, nome COLLATE NOCASE").fetchall()
    forn_tipos = {r['nome']: (r['tipo'] or 'custo') for r in db.execute('SELECT nome, tipo FROM ep_fornecedores').fetchall()}

    datas_matriz = sorted(datas_set)
    fornecedores_matriz = sorted(saidas.keys())
    cats_matriz = sorted(saidas_cat_matriz.keys())

    db.close()
    return render_template('fluxo_caixa.html',
        lancamentos=lancamentos,
        total_geral=total_geral,
        total_pago=total_pago,
        total_pendente=total_pendente,
        total_vencido=total_vencido,
        hoje=hoje,
        datas_matriz=datas_matriz,
        fornecedores_matriz=fornecedores_matriz,
        saidas_matriz=dict(saidas),
        saidas_cat_matriz=dict(saidas_cat_matriz),
        saidas_item_matriz=saidas_item_matriz,
        cats_matriz=cats_matriz,
        forn_tipos=forn_tipos,
        entradas_por_data=dict(entradas_por_data),
        entradas_db=entradas_db,
        saidas_db=saidas_db,
        grupos=grupos,
        totais_grupo=totais_grupo,
        total_custos=total_custos,
        total_despesas=total_despesas,
        clientes=clientes,
        categorias=categorias)

# ─────────────────────────────────────────────────────────────────────────────

init_db()

import acesso
acesso.init_app(app)

import financeiro
financeiro.init_app(app, get_db)
movimentos.init_app(app, get_db)

import compras_pedidos as _oc
_oc.register(app, get_db, CAFE_FICHA_INSUMOS)
import sugestao_compras as _sg
_sg.register(app, get_db)
import consumo_interno as _ci
_ci.register(app, get_db)

if DB_PERSISTENTE:      # só o banco online tinha a hora adiantada
    import corrige_hora
    _dbh = get_db()
    print(f'[HORA] registros corrigidos: {corrige_hora.corrigir(_dbh, _backup_db)}', flush=True)
    _dbh.close()


if __name__ == '__main__':
    import webbrowser, threading
    threading.Timer(1.2, lambda: webbrowser.open('http://localhost:5000')).start()
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=False, host='0.0.0.0', port=port)
