"""Sugestão de compras (P75) no sistema: rodadas enviadas após o tipo 2, caixa de pedido por PDV, Compra 1/2/3."""
import json, math, re, unicodedata
from datetime import datetime
from flask import render_template, request, redirect, url_for, flash, jsonify

PDVS = [('H.Port', 'Português'), ('S.Amaro', 'Amaro'), ('Izabel', 'Izabel'), ('Amaro2', 'Amaro 2'),
        ('Agnus', 'Agnus'), ('Aeroporto', 'Aeroporto'), ('Hosp. Bahia', 'Hosp. Bahia'), ('Bahia Concierge', 'Bahia Conc.')]
CODS = [c for c, _ in PDVS]
COMPRAS = {1: 'Compra 1 · entrega de quinta', 2: 'Compra 2 · próx. segunda/terça'}


def init_tables(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS sg_rodadas (
            id INTEGER PRIMARY KEY AUTOINCREMENT, criada_em TEXT, fonte TEXT, n_linhas INTEGER);
        CREATE TABLE IF NOT EXISTS sg_linhas (
            id INTEGER PRIMARY KEY AUTOINCREMENT, rodada_id INTEGER NOT NULL, ordem INTEGER,
            categoria TEXT, produto TEXT, fornecedor TEXT, qtd_min REAL, preco REAL,
            est_central REAL, desejado REAL,
            c1_total REAL, c2_total REAL, aj1 REAL, aj2 REAL);
        CREATE INDEX IF NOT EXISTS ix_sg_linhas_r ON sg_linhas(rodada_id);
        CREATE TABLE IF NOT EXISTS sg_estado (
            rodada_id INTEGER NOT NULL, compra INTEGER NOT NULL, fornecedor TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'rascunho', pedido_id INTEGER, atualizado_em TEXT,
            PRIMARY KEY (rodada_id, compra, fornecedor));
        CREATE TABLE IF NOT EXISTS sg_cancel (
            id INTEGER PRIMARY KEY AUTOINCREMENT, rodada_id INTEGER, compra INTEGER, linha_id INTEGER,
            fornecedor TEXT, qtd REAL, em TEXT);
        CREATE TABLE IF NOT EXISTS sg_dest (
            linha_id INTEGER NOT NULL, compra INTEGER NOT NULL, destino TEXT NOT NULL,
            sugerida REAL DEFAULT 0, pedir REAL, fora INTEGER DEFAULT 0,
            PRIMARY KEY (linha_id, compra, destino));
    ''')
    db.commit()


# nome do destino nos pedidos -> código das colunas da P75
DEST_COD = {'Portugues': 'H.Port', 'Amaro': 'S.Amaro', 'Izabel': 'Izabel', 'Amaro 2': 'Amaro2', 'Agnus': 'Agnus',
            'Aeroporto': 'Aeroporto', 'Hosp. Bahia': 'Hosp. Bahia', 'Bahia Concierge': 'Bahia Concierge', 'Central': 'Central'}


def _chave(t):
    t = unicodedata.normalize('NFD', str(t or ''))
    t = ''.join(c for c in t if unicodedata.category(c) != 'Mn').upper()
    return re.sub(r'\s+', ' ', t).strip()


def _a_caminho(db):
    """Pedidos de revenda ABERTOS (enviados, ainda não recebidos): chave do produto -> total, por destino e nº dos pedidos."""
    out = {}
    pedidos = {}
    for it in db.execute('''SELECT i.id, i.nome, i.qtd_pedida, p.id AS pid, p.fornecedor
                            FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                            WHERE p.status='aberto' AND p.tipo='revenda' ''').fetchall():
        o = out.setdefault(_chave(it['nome']), {'total': 0.0, 'dest': {}, 'pedidos': []})
        q = _n(it['qtd_pedida'])
        o['total'] += q
        if it['pid'] not in [x[0] for x in o['pedidos']]:
            o['pedidos'].append((it['pid'], it['fornecedor']))
        dist = db.execute('SELECT destino, qtd_pedida FROM oc_distrib WHERE item_id=?', (it['id'],)).fetchall()
        for d in dist:
            cod = DEST_COD.get(d['destino'])
            if cod and _n(d['qtd_pedida']):
                o['dest'][cod] = o['dest'].get(cod, 0.0) + _n(d['qtd_pedida'])
    return out


def _n(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def register(app, get_db):
    @app.route('/sugestao-compras')
    def sg_tela():
        db = get_db(); init_tables(db)
        rid = request.args.get('rodada', type=int)
        rodadas = [dict(r) for r in db.execute('SELECT * FROM sg_rodadas ORDER BY id DESC LIMIT 20')]
        rod = next((r for r in rodadas if r['id'] == rid), rodadas[0] if rodadas else None)
        linhas = []
        caminho = {}
        try:
            caminho = _a_caminho(db)
        except Exception:
            caminho = {}
        if rod:
            dest = {}
            for d in db.execute('''SELECT d.* FROM sg_dest d JOIN sg_linhas l ON l.id=d.linha_id WHERE l.rodada_id=?''', (rod['id'],)):
                dest.setdefault(d['linha_id'], {}).setdefault(d['compra'], {})[d['destino']] = dict(d)
            for l in db.execute('SELECT * FROM sg_linhas WHERE rodada_id=? ORDER BY ordem', (rod['id'],)):
                x = dict(l); x['dest'] = dest.get(l['id'], {})
                x['cam'] = caminho.get(_chave(l['produto']))
                linhas.append(x)
        estados = {}
        if rod:
            for e in db.execute('SELECT * FROM sg_estado WHERE rodada_id=?', (rod['id'],)):
                estados.setdefault(str(e['compra']), {})[e['fornecedor']] = {'estado': e['estado'], 'pedido_id': e['pedido_id']}
        db.close()
        return render_template('sg_tela.html', rod=rod, rodadas=rodadas, linhas=linhas, PDVS=PDVS, COMPRAS=COMPRAS, estados=estados)

    @app.route('/sugestao-compras/importar', methods=['POST'])
    def sg_importar():
        """JSON do enviar_sugestao.py: {fonte, linhas:[{categoria, produto, fornecedor, qtd_min, preco, est_central,
        desejado, c1_total, c2_total, dest:{cod:{c1, c2, fora}}}]}. Cria uma rodada nova; as anteriores ficam guardadas."""
        dados = request.get_json(silent=True) or {}
        linhas = dados.get('linhas') or []
        if not linhas:
            return jsonify({'erro': 'sem linhas'}), 400
        db = get_db(); init_tables(db)
        rid = db.execute('INSERT INTO sg_rodadas (criada_em, fonte, n_linhas) VALUES (?,?,?)',
                         (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), dados.get('fonte') or '', len(linhas))).lastrowid
        for i, l in enumerate(linhas):
            ds = l.get('dest') or {}
            s1 = sum(_n((ds.get(c) or {}).get('c1')) for c in CODS)
            s2 = sum(_n((ds.get(c) or {}).get('c2')) for c in CODS)
            lid = db.execute('''INSERT INTO sg_linhas (rodada_id, ordem, categoria, produto, fornecedor, qtd_min, preco,
                                est_central, desejado, c1_total, c2_total, aj1, aj2) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                             (rid, i, l.get('categoria'), l.get('produto'), l.get('fornecedor'), _n(l.get('qtd_min')) or None,
                              _n(l.get('preco')) or None, _n(l.get('est_central')), _n(l.get('desejado')),
                              _n(l.get('c1_total')), _n(l.get('c2_total')),
                              _n(l.get('c1_total')) - s1, _n(l.get('c2_total')) - s2)).lastrowid
            for c in CODS:
                d = ds.get(c) or {}
                for n in (1, 2):
                    db.execute('INSERT INTO sg_dest (linha_id, compra, destino, sugerida, pedir, fora) VALUES (?,?,?,?,?,?)',
                               (lid, n, c, _n(d.get(f'c{n}')), None, 1 if d.get('fora') else 0))
        db.commit(); db.close()
        return jsonify({'rodada': rid, 'linhas': len(linhas)})

    @app.route('/sugestao-compras/pedir', methods=['POST'])
    def sg_pedir():
        d = request.get_json(silent=True) or {}
        v = d.get('valor')
        v = None if v in (None, '') else max(0.0, _n(v))
        db = get_db(); init_tables(db)
        db.execute('UPDATE sg_dest SET pedir=? WHERE linha_id=? AND compra=? AND destino=? AND fora=0',
                   (v, d.get('linha'), d.get('compra'), d.get('destino')))
        db.commit(); db.close()
        return jsonify({'ok': True})

    @app.route('/sugestao-compras/estado', methods=['POST'])
    def sg_estado():
        d = request.get_json(silent=True) or {}
        est = d.get('estado')
        if est not in ('rascunho', 'enviado'):
            return jsonify({'erro': 'estado inválido'}), 400
        db = get_db(); init_tables(db)
        atual = db.execute('SELECT estado FROM sg_estado WHERE rodada_id=? AND compra=? AND fornecedor=?',
                           (d.get('rodada'), d.get('compra'), d.get('fornecedor'))).fetchone()
        if atual and atual['estado'] == 'confirmado':
            db.close(); return jsonify({'erro': 'já virou pedido de compra'}), 409
        db.execute('''INSERT INTO sg_estado (rodada_id, compra, fornecedor, estado, atualizado_em) VALUES (?,?,?,?,?)
                      ON CONFLICT(rodada_id, compra, fornecedor) DO UPDATE SET estado=excluded.estado, atualizado_em=excluded.atualizado_em''',
                   (d.get('rodada'), d.get('compra'), d.get('fornecedor'), est, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        db.commit(); db.close()
        return jsonify({'ok': True})

    @app.route('/sugestao-compras/confirmar', methods=['POST'])
    def sg_confirmar():
        """O fornecedor confirmou: cria o pedido de compra (revenda, aberto) com a divisão por PDV; os itens desmarcados
        (fornecedor não tem) não entram no pedido e ficam como pendência (Compra 3)."""
        d = request.get_json(silent=True) or {}
        rid, compra, forn = d.get('rodada'), d.get('compra'), (d.get('fornecedor') or '').strip()
        itens = d.get('itens') or []
        if not forn or compra not in (1, 2) or not itens:
            return jsonify({'erro': 'dados incompletos'}), 400
        db = get_db(); init_tables(db)
        atual = db.execute('SELECT estado FROM sg_estado WHERE rodada_id=? AND compra=? AND fornecedor=?', (rid, compra, forn)).fetchone()
        if atual and atual['estado'] == 'confirmado':
            db.close(); return jsonify({'erro': 'esta compra deste fornecedor já virou pedido'}), 409
        agora = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        revenda = {_chave(r['nome']): r for r in db.execute('SELECT id, nome, unidade FROM estoque_revenda').fetchall()}
        ok = [i for i in itens if i.get('ok') and _n(i.get('qtd')) > 0]
        pid = None
        if ok:
            pid = db.execute('''INSERT INTO oc_pedidos (tipo, fornecedor, data_pedido, data_prevista, status, obs, criado_em)
                                VALUES ('revenda', ?, ?, ?, 'aberto', ?, ?)''',
                             (forn, agora[:10], d.get('data_prevista') or None,
                              f'Criado pela Sugestão de Compras · Compra {compra}', agora)).lastrowid
            inv = {v: k for k, v in DEST_COD.items()}
            for i in ok:
                r = revenda.get(_chave(i.get('produto')))
                iid = db.execute('''INSERT INTO oc_itens (pedido_id, ref_id, nome, unidade, qtd_pedida, preco_unit) VALUES (?,?,?,?,?,?)''',
                                 (pid, r['id'] if r else None, i.get('produto'), (r['unidade'] if r else None) or 'un',
                                  _n(i.get('qtd')), _n(i.get('preco')) or None)).lastrowid
                for cod, q in (i.get('dest') or {}).items():
                    if _n(q) > 0 and cod in inv:
                        db.execute('INSERT INTO oc_distrib (item_id, destino, qtd_pedida) VALUES (?,?,?)', (iid, inv[cod], _n(q)))
            db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                       (pid, f'Criado a partir da Sugestão de Compras (Compra {compra})', None, None, None, agora))
        for i in itens:
            lid = i.get('linha')
            if i.get('ok'):
                db.execute('UPDATE sg_dest SET pedir=NULL WHERE linha_id=? AND compra=?', (lid, compra))
            else:   # fornecedor não tem: zera o "a pedir" e a diferença aparece na Compra 3
                db.execute('UPDATE sg_dest SET pedir=0 WHERE linha_id=? AND compra=? AND fora=0', (lid, compra))
                db.execute('INSERT INTO sg_cancel (rodada_id, compra, linha_id, fornecedor, qtd, em) VALUES (?,?,?,?,?,?)',
                           (rid, compra, lid, forn, _n(i.get('qtd')), agora))
        db.execute('''INSERT INTO sg_estado (rodada_id, compra, fornecedor, estado, pedido_id, atualizado_em) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(rodada_id, compra, fornecedor) DO UPDATE SET estado='confirmado', pedido_id=excluded.pedido_id, atualizado_em=excluded.atualizado_em''',
                   (rid, compra, forn, 'confirmado', pid, agora))
        db.commit(); db.close()
        return jsonify({'pedido_id': pid, 'itens': len(ok), 'cancelados': len(itens) - len(ok)})
