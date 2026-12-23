"""Baixa de estoque: produtos do Estoque Central (revenda e insumos) que saem por avaria, consumo interno ou
ajuste de inventário (sumiu / destino desconhecido; sempre com quem fez).

Revenda que veio por pedido de compra: a baixa é abatida do saldo livre das notas (mais antiga primeiro),
como se fosse lançada na coluna "Consumo interno" da separação, para o quadro "Sem planejado" e a
separação continuarem batendo com o estoque. O que está planejado para os PDVs não pode ser consumido.
"""
import json
from datetime import datetime

from flask import render_template, request, redirect, url_for, flash

import compras_pedidos as oc

TOL = 0.005
MOTIVOS = ('Consumo interno', 'Avaria', 'Ajuste de inventário')


def _coluna(motivo):
    return {'Avaria': 'qtd_avaria', 'Ajuste de inventário': 'qtd_ajuste'}.get(motivo, 'qtd_consumo')


def _f(v):
    return oc._f(v)


def init_tables(db):
    db.execute('''CREATE TABLE IF NOT EXISTS consumo_interno (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data TEXT NOT NULL,              -- dia do consumo
        em TEXT NOT NULL,                -- quando foi lançado
        origem TEXT NOT NULL,            -- 'revenda' | 'insumo'
        ref_id INTEGER NOT NULL,
        nome TEXT NOT NULL,
        unidade TEXT,
        qtd REAL NOT NULL,
        baixado REAL NOT NULL,           -- o que saiu do estoque (o estoque não fica negativo)
        custo_unit REAL,
        motivo TEXT,
        quem TEXT NOT NULL,
        alocacao TEXT,                   -- revenda: [[item_id, qtd], ...] abatido das notas
        excluido_em TEXT,
        excluido_por TEXT
    )''')
    db.commit()


def _produtos(db):
    """Produtos que podem ser consumidos: revenda da Central e insumos guardados na Central."""
    livres = oc._saldo_livre(db, todos=True)
    plano = {g['ref_id']: g['plano'] for (t, _), g in livres.items() if t == 'revenda' and g['ref_id']}
    out = []
    for r in db.execute('''SELECT id, nome, unidade, estoque_atual, preco, categoria FROM estoque_revenda
                           WHERE pdv='Central' AND ativo=1 ORDER BY nome COLLATE NOCASE''').fetchall():
        est, pl = r['estoque_atual'] or 0, plano.get(r['id'], 0)
        out.append({'k': f'r{r["id"]}', 'origem': 'revenda', 'id': r['id'], 'nome': r['nome'],
                    'unidade': r['unidade'] or 'un', 'estoque': round(est, 4), 'plano': round(pl, 4),
                    'livre': round(est - pl, 4), 'custo': r['preco'], 'grupo': r['categoria'] or 'Revenda'})
    for r in db.execute('''SELECT id, nome, unidade_uso, estoque_central, preco_compra, fator_conversao, categoria
                           FROM insumos WHERE COALESCE(local_estoque,'Cozinha') IN ('Central','Ambos')
                              OR COALESCE(estoque_central,0) > 0
                           ORDER BY nome COLLATE NOCASE''').fetchall():
        est = r['estoque_central'] or 0
        custo = (r['preco_compra'] / (r['fator_conversao'] or 1)) if r['preco_compra'] else None
        out.append({'k': f'i{r["id"]}', 'origem': 'insumo', 'id': r['id'], 'nome': r['nome'],
                    'unidade': r['unidade_uso'] or 'un', 'estoque': round(est, 4), 'plano': 0,
                    'livre': round(est, 4), 'custo': custo, 'grupo': 'Insumo · ' + (r['categoria'] or 'sem categoria')})
    return out, livres


def _alocar(db, livres, ref_id, qtd, cid, quem, motivo, agora):
    """Abate qtd do saldo livre das notas deste produto (mais antiga primeiro). Devolve [[item_id, q], ...]."""
    g = livres.get(('revenda', ref_id))
    aloc, resto = [], qtd
    for n in (g['notas'] if g else []):
        if resto <= TOL:
            break
        q = round(min(resto, n['qtd']), 4)
        if q <= TOL:
            continue
        rodada = db.execute('SELECT COALESCE(MAX(rodada),0)+1 FROM oc_sep_log WHERE item_id=?', (n['item_id'],)).fetchone()[0]
        col = _coluna(motivo)
        db.execute(f'''UPDATE oc_itens SET {col}=ROUND(COALESCE({col},0)+?,4),
                      obs_baixa=TRIM(COALESCE(obs_baixa||' · ','')||?) WHERE id=?''',
                   (q, f'Baixa de estoque #{cid}: {motivo}', n['item_id']))
        db.execute('''INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs)
                      VALUES (?,?,?,?,?,?,?,?)''',
                   (n['id'], n['item_id'], rodada, motivo, q, quem, agora, f'Baixa de estoque #{cid}'))
        aloc.append([n['item_id'], q])
        resto = round(resto - q, 4)
    return aloc


def _mes_anterior(mes):
    a, m = int(mes[:4]), int(mes[5:7])
    return f'{a - 1}-12' if m == 1 else f'{a}-{m - 1:02d}'


def _mes_seguinte(mes):
    a, m = int(mes[:4]), int(mes[5:7])
    return f'{a + 1}-01' if m == 12 else f'{a}-{m + 1:02d}'


def register(app, get_db):

    @app.route('/consumo-interno')
    def consumo_interno_antigo():
        return redirect(url_for('consumo_interno', **request.args))

    @app.route('/baixa-estoque', methods=['GET', 'POST'])
    def consumo_interno():
        db = get_db(); oc.init_tables(db); init_tables(db)
        if request.method == 'POST':
            f = request.form
            quem = (f.get('quem') or '').strip()
            motivo = (f.get('motivo') or '').strip()
            data = (f.get('data') or '').strip() or datetime.now().strftime('%Y-%m-%d')
            if not quem:
                db.close(); flash('Informe quem fez a baixa.', 'danger')
                return redirect(url_for('consumo_interno'))
            if motivo not in MOTIVOS:
                db.close(); flash('Escolha o motivo da baixa: Avaria, Consumo interno ou Ajuste de inventário.', 'danger')
                return redirect(url_for('consumo_interno'))
            prods, livres = _produtos(db)
            por_k = {p['k']: p for p in prods}
            linhas = []
            for k, q in zip(f.getlist('prod'), f.getlist('qtd')):
                q = _f(q)
                if not k and not q:
                    continue
                p = por_k.get(k)
                if not p:
                    db.close(); flash('Escolha o produto na lista em todas as linhas.', 'danger')
                    return redirect(url_for('consumo_interno'))
                if not q or q <= 0:
                    db.close(); flash(f'Informe a quantidade de {p["nome"]}.', 'danger')
                    return redirect(url_for('consumo_interno'))
                linhas.append((p, q))
            if not linhas:
                db.close(); flash('Escolha pelo menos um produto e a quantidade.', 'warning')
                return redirect(url_for('consumo_interno'))
            # o mesmo produto em duas linhas soma
            soma = {}
            for p, q in linhas:
                soma[p['k']] = soma.get(p['k'], 0) + q
            erros, acima = [], []
            for k, q in soma.items():
                p = por_k[k]
                if p['plano'] > TOL and q > p['livre'] + TOL:
                    erros.append(f'{p["nome"]}: só {max(p["livre"], 0):g} livre(s); '
                                 f'{p["plano"]:g} já está(ão) planejado(s) para os PDVs')
                elif q > p['estoque'] + TOL:
                    acima.append(f'{p["nome"]} (estoque {p["estoque"]:g})')
            if erros:
                db.close()
                flash('Nada foi lançado. ' + '; '.join(erros) + '. Para baixar o planejado, diminua o PDV na separação da nota.', 'danger')
                return redirect(url_for('consumo_interno'))
            if acima and not f.get('acima'):
                db.close()
                flash('Nada foi lançado: a quantidade passa do estoque do sistema em ' + '; '.join(acima) + '.', 'danger')
                return redirect(url_for('consumo_interno'))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            est = {k: por_k[k]['estoque'] for k in soma}
            total = 0
            for p, q in linhas:
                baixado = round(min(q, max(est[p['k']], 0)), 4)
                est[p['k']] = round(est[p['k']] - baixado, 4)
                cid = db.execute('''INSERT INTO consumo_interno (data, em, origem, ref_id, nome, unidade, qtd, baixado,
                                    custo_unit, motivo, quem) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                                 (data, agora, p['origem'], p['id'], p['nome'], p['unidade'], q, baixado,
                                  p['custo'], motivo, quem)).lastrowid
                if p['origem'] == 'revenda':
                    if baixado > TOL:
                        db.execute('UPDATE estoque_revenda SET estoque_atual=ROUND(COALESCE(estoque_atual,0)-?,4) WHERE id=?',
                                   (baixado, p['id']))
                        aloc = _alocar(db, livres, p['id'], baixado, cid, quem, motivo, agora)
                        db.execute('UPDATE consumo_interno SET alocacao=? WHERE id=?', (json.dumps(aloc), cid))
                        livres = oc._saldo_livre(db, todos=True)
                elif baixado > TOL:
                    ins = db.execute('SELECT estoque_atual, estoque_central FROM insumos WHERE id=?', (p['id'],)).fetchone()
                    c0, n0 = ins['estoque_atual'] or 0, ins['estoque_central'] or 0
                    n1 = round(n0 - baixado, 4)
                    db.execute('UPDATE insumos SET estoque_central=? WHERE id=?', (n1, p['id']))
                    db.execute('''INSERT INTO insumo_ajuste_log (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
                                  estoque_cozinha_depois, estoque_central_depois, obs) VALUES (?,?,?,?,?,?,?)''',
                               (p['id'], data, c0, n0, c0, n1, f'Baixa de estoque #{cid}: {motivo}'))
                total += q * (p['custo'] or 0)
            db.commit(); db.close()
            rs = f'{total:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
            flash(f'Baixa de estoque lançada ({motivo}): {len(linhas)} produto(s), R$ {rs} em custo. Já saiu do Estoque Central.', 'success')
            return redirect(url_for('consumo_interno', mes=data[:7]))

        mes = request.args.get('mes') or datetime.now().strftime('%Y-%m')
        try:
            datetime.strptime(mes, '%Y-%m')
        except ValueError:
            mes = datetime.now().strftime('%Y-%m')
        prods, _ = _produtos(db)
        lanc = [dict(r) for r in db.execute('''SELECT * FROM consumo_interno WHERE excluido_em IS NULL AND substr(data,1,7)=?
                                               ORDER BY data DESC, id DESC''', (mes,)).fetchall()]
        for l in lanc:
            l['fonte'] = 'tela'
        # avaria e consumo lançados direto na separação das notas
        for r in db.execute('''SELECT l.em, l.qtd, l.por, l.obs, l.destino, l.pedido_id, i.nome, i.unidade, i.preco_nf, i.preco_unit
                               FROM oc_sep_log l JOIN oc_itens i ON i.id=l.item_id
                               WHERE l.destino IN ('Consumo interno','Avaria','Ajuste de inventário')
                                 AND COALESCE(l.obs,'') NOT LIKE 'Consumo interno #%'
                                 AND COALESCE(l.obs,'') NOT LIKE 'Baixa de estoque #%'
                                 AND substr(l.em,1,7)=?''', (mes,)).fetchall():
            lanc.append({'fonte': 'nota', 'data': r['em'][:10], 'em': r['em'], 'nome': r['nome'], 'unidade': r['unidade'],
                         'qtd': r['qtd'], 'baixado': r['qtd'], 'custo_unit': r['preco_nf'] if r['preco_nf'] is not None else r['preco_unit'],
                         'motivo': r['destino'], 'detalhe': r['obs'], 'quem': r['por'], 'pedido_id': r['pedido_id']})
        lanc.sort(key=lambda l: (l['data'], l['em']), reverse=True)
        resumo = {}
        for l in lanc:
            l['custo'] = (l['custo_unit'] or 0) * l['qtd'] if l['custo_unit'] is not None else None
            g = resumo.setdefault(l['nome'], {'nome': l['nome'], 'unidade': l['unidade'], 'qtd': 0, 'custo': 0, 'sem_custo': False})
            g['qtd'] += l['qtd']
            g['custo'] += l['custo'] or 0
            g['sem_custo'] = g['sem_custo'] or l['custo'] is None
        resumo = sorted(resumo.values(), key=lambda g: -g['custo'])
        total = sum(l['custo'] or 0 for l in lanc)
        por_motivo = {m: sum(l['custo'] or 0 for l in lanc if (l['motivo'] or 'Consumo interno') == m) for m in MOTIVOS}
        db.close()
        return render_template('consumo_interno.html', prods=prods, lanc=lanc, resumo=resumo, total=total, mes=mes, MOTIVOS=MOTIVOS, por_motivo=por_motivo,
                               mes_ant=_mes_anterior(mes), mes_seg=_mes_seguinte(mes),
                               hoje=datetime.now().strftime('%Y-%m-%d'))

    @app.route('/baixa-estoque/<int:cid>/excluir', methods=['POST'])
    def consumo_interno_excluir(cid):
        db = get_db(); oc.init_tables(db); init_tables(db)
        c = db.execute('SELECT * FROM consumo_interno WHERE id=? AND excluido_em IS NULL', (cid,)).fetchone()
        quem = (request.form.get('por') or '').strip()
        if not c:
            db.close(); return redirect(url_for('consumo_interno'))
        if not quem:
            db.close(); flash('Informe quem está desfazendo o lançamento.', 'danger')
            return redirect(url_for('consumo_interno', mes=c['data'][:7]))
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        devolver = c['baixado'] or 0
        motivo = c['motivo'] if c['motivo'] in MOTIVOS else 'Consumo interno'
        col = _coluna(motivo)
        if c['origem'] == 'revenda':
            for iid, q in json.loads(c['alocacao'] or '[]'):
                it = db.execute('SELECT pedido_id FROM oc_itens WHERE id=?', (iid,)).fetchone()
                if not it:
                    devolver -= q   # a nota foi excluída e já tirou este produto do estoque
                    continue
                db.execute(f'''UPDATE oc_itens SET {col}=NULLIF(ROUND(COALESCE({col},0)-?,4),0),
                              obs_baixa=REPLACE(obs_baixa, ?, ?) WHERE id=?''',
                           (q, f'Baixa de estoque #{cid}', f'Baixa de estoque #{cid} (desfeita)', iid))
                rodada = db.execute('SELECT COALESCE(MAX(rodada),0)+1 FROM oc_sep_log WHERE item_id=?', (iid,)).fetchone()[0]
                db.execute('''INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs)
                              VALUES (?,?,?,?,?,?,?,?)''',
                           (it['pedido_id'], iid, rodada, motivo, -q, quem, agora, f'Baixa de estoque #{cid} desfeita'))
            if devolver > TOL:
                db.execute('UPDATE estoque_revenda SET estoque_atual=ROUND(COALESCE(estoque_atual,0)+?,4) WHERE id=?',
                           (devolver, c['ref_id']))
        elif devolver > TOL:
            ins = db.execute('SELECT estoque_atual, estoque_central FROM insumos WHERE id=?', (c['ref_id'],)).fetchone()
            if ins:
                c0, n0 = ins['estoque_atual'] or 0, ins['estoque_central'] or 0
                n1 = round(n0 + devolver, 4)
                db.execute('UPDATE insumos SET estoque_central=? WHERE id=?', (n1, c['ref_id']))
                db.execute('''INSERT INTO insumo_ajuste_log (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
                              estoque_cozinha_depois, estoque_central_depois, obs) VALUES (?,?,?,?,?,?,?)''',
                           (c['ref_id'], agora[:10], c0, n0, c0, n1, f'Baixa de estoque #{cid} desfeita'))
        db.execute('UPDATE consumo_interno SET excluido_em=?, excluido_por=? WHERE id=?', (agora, quem, cid))
        db.commit(); db.close()
        flash(f'Baixa desfeita: {c["nome"]} voltou para o Estoque Central.', 'success')
        return redirect(url_for('consumo_interno', mes=c['data'][:7]))
