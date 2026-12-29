"""Pedidos de Compra: pedido com itens divididos por destino, conferência pelo
estoque, alertas de divergência para o comprador e separação por PDV."""
import os
import json
import unicodedata
from datetime import datetime
from flask import render_template, request, redirect, url_for, flash, jsonify, send_from_directory, abort
from werkzeug.utils import secure_filename

TIPOS = {'insumos': 'Insumos (cozinha)', 'revenda': 'Revenda (PDVs)', 'cafe': 'Café (máquinas)'}
CAFE_INS = []  # preenchido no register com CAFE_FICHA_INSUMOS do app
DESTINOS = {
    'insumos': ['Compra', 'Cozinha', 'Central'],  # o pedido usa só 'Compra'; Cozinha/Central é escolhido na entrada
    # mesma sequência das colunas "Comprar" da planilha de reposição; Central sempre por último
    'revenda': ['Portugues', 'Amaro', 'Izabel', 'Amaro 2', 'Agnus', 'Aeroporto',
                'Hosp. Bahia', 'Bahia Concierge', 'Central'],
    'cafe': ['Portugues', 'Amaro', 'Izabel', 'Central'],  # PDVs com máquina de café
}
STATUS = {'aberto': 'Aguardando entrega', 'recebido': 'Recebido',
          'separado': 'Baixado 100%', 'ajustado': 'Ajustado'}   # ajustado: fechado pelo ajuste geral de inventário
TOL = 0.005  # diferença mínima para contar divergência


def _f(v):
    v = (v or '').strip().replace('R$', '').strip()
    if ',' in v:
        v = v.replace('.', '').replace(',', '.')
    try:
        return float(v)
    except ValueError:
        return None


def _agora():
    return datetime.now().strftime('%Y-%m-%d %H:%M')


def _preco_cadastro(db, tipo, ref_id):
    """(preço, unidade) registrados hoje no cadastro do produto."""
    if tipo == 'revenda':
        r = db.execute('SELECT preco, unidade FROM estoque_revenda WHERE id=?', (ref_id,)).fetchone()
    elif tipo == 'insumos':
        r = db.execute('SELECT preco_compra, unidade_compra FROM insumos WHERE id=?', (ref_id,)).fetchone()
    else:
        ins = _cafe_ins(ref_id)
        if not ins:
            return None, None
        u = db.execute("SELECT preco_novo FROM oc_precos WHERE tipo='cafe' AND ref_id=? ORDER BY id DESC LIMIT 1",
                       (ref_id,)).fetchone()
        return (u[0] if u else round(ins['rs_cx'] / (ins['pct_cx'] or 1), 2)), 'pct'
    return (r[0], r[1]) if r else (None, None)


def _registrar_preco(db, tipo, ref_id, nome, unidade, preco, fornecedor, pedido_id, origem, em=None):
    """O último preço digitado passa a ser o do cadastro; toda mudança fica em oc_precos.
    Unidade diferente da do cadastro (ex.: caixa x unidade) não mexe no preço. Devolve False nesse caso."""
    if not ref_id or not preco or preco <= 0:
        return True
    atual, unid_cad = _preco_cadastro(db, tipo, ref_id)
    if unid_cad and unidade and unidade.strip().lower() != unid_cad.strip().lower():
        return False
    if atual is not None and abs(atual - preco) < 0.005:
        return True
    if tipo == 'revenda':
        db.execute("UPDATE estoque_revenda SET preco=? WHERE nome=(SELECT nome FROM estoque_revenda WHERE id=?)",
                   (preco, ref_id))
    elif tipo == 'insumos':
        db.execute('UPDATE insumos SET preco_compra=?, data_revisao_custo=? WHERE id=?',
                   (preco, (em or _agora())[:10], ref_id))
    db.execute('''INSERT INTO oc_precos (tipo, ref_id, nome, unidade, preco_anterior, preco_novo, fornecedor,
                  pedido_id, origem, em) VALUES (?,?,?,?,?,?,?,?,?,?)''',
               (tipo, ref_id, nome, unidade, atual or None, preco, fornecedor, pedido_id, origem, em or _agora()))
    return True


def _precos_do_pedido(db, pid, origem, coluna='preco_unit'):
    ped = db.execute('SELECT * FROM oc_pedidos WHERE id=?', (pid,)).fetchone()
    fora = []
    for it in db.execute('SELECT * FROM oc_itens WHERE pedido_id=? ORDER BY id', (pid,)).fetchall():
        if not _registrar_preco(db, ped['tipo'], it['ref_id'], it['nome'], it['unidade'], it[coluna],
                                ped['fornecedor'], pid, origem):
            fora.append(it['nome'])
    if fora:
        flash('Preço não atualizado no cadastro (unidade diferente da cadastrada): ' + ', '.join(fora), 'warning')


def _iniciar_precos(db):
    """Primeira vez: aplica, em ordem, os preços dos pedidos já lançados."""
    if db.execute('SELECT 1 FROM oc_precos LIMIT 1').fetchone():
        return
    for it in db.execute('''SELECT i.*, p.tipo, p.fornecedor, p.data_pedido, p.criado_em FROM oc_itens i
                             JOIN oc_pedidos p ON p.id=i.pedido_id ORDER BY p.data_pedido, p.id, i.id''').fetchall():
        _registrar_preco(db, it['tipo'], it['ref_id'], it['nome'], it['unidade'],
                         it['preco_nf'] or it['preco_unit'], it['fornecedor'], it['pedido_id'], 'pedido',
                         it['data_pedido'] or (it['criado_em'] or '')[:16])
    db.commit()


def _iniciar_packs(db):
    """Unidades por pack/display dos produtos de revenda; na primeira vez, carrega pack_inicial.json."""
    db.execute('CREATE TABLE IF NOT EXISTS oc_pack (ref_id INTEGER PRIMARY KEY, un_pack REAL NOT NULL)')
    if db.execute('SELECT 1 FROM oc_pack LIMIT 1').fetchone():
        return
    arq = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack_inicial.json')
    if not os.path.exists(arq):
        return
    with open(arq, encoding='utf-8') as fh:
        packs = json.load(fh)
    for r in db.execute("SELECT id, nome FROM estoque_revenda WHERE pdv='Central'").fetchall():
        if r['nome'] in packs:
            db.execute('INSERT OR IGNORE INTO oc_pack (ref_id, un_pack) VALUES (?,?)', (r['id'], packs[r['nome']]))
    db.commit()


def _packs(db, tipo):
    if tipo != 'revenda':
        return {}
    return {r['ref_id']: r['un_pack'] for r in db.execute('SELECT ref_id, un_pack FROM oc_pack').fetchall()}


def _salvar_packs(db, itens, form):
    """Grava o que foi digitado em "Un./pack" na conferência; apagar o campo (ou 0/1) remove o pack."""
    for it in itens:
        chave = f'pack_{it["id"]}'
        if chave not in form or not it['ref_id']:
            continue
        v = _f(form.get(chave))
        if v and v > 1:
            db.execute('INSERT OR REPLACE INTO oc_pack (ref_id, un_pack) VALUES (?,?)', (it['ref_id'], v))
        else:
            db.execute('DELETE FROM oc_pack WHERE ref_id=?', (it['ref_id'],))


def _dividir(total, partes):
    """Reparte `total` na proporção de `partes` (dict destino -> quantidade), em números inteiros quando possível."""
    base = sum(partes.values())
    if base <= 0:
        return {k: 0 for k in partes}
    if total >= base:
        return dict(partes)
    ex = {k: v * total / base for k, v in partes.items()}
    if any(abs(v - round(v)) > TOL for v in list(partes.values()) + [total]):
        return ex
    got = {k: int(v + 1e-9) for k, v in ex.items()}
    for k in sorted(ex, key=lambda k: ex[k] - got[k], reverse=True)[:int(round(total)) - sum(got.values())]:
        got[k] += 1
    return got


def _precos_finais(linhas, desconto, acrescimo=0):
    """linhas = [(qtd recebida, preço do pedido, preço impresso na nota)]. Devolve o custo final de cada uma,
    com o desconto e os acréscimos (IPI, frete, outras despesas) da nota.
    Se nota - desconto + acréscimos = pedido, vale o preço do pedido. Senão, o desconto abate primeiro o que
    veio mais caro que o pedido, o acréscimo completa primeiro o que veio mais barato, e o que sobrar de
    cada um é repartido por valor entre os produtos."""
    final = [b for _, _, b in linhas]
    desconto, acrescimo = max(desconto or 0, 0), max(acrescimo or 0, 0)
    if not desconto and not acrescimo:
        return final
    val = [i for i, (q, _, b) in enumerate(linhas) if q > 0 and b]
    bruto = sum(linhas[i][0] * linhas[i][2] for i in val)
    if not bruto:
        return final
    if all(linhas[i][1] for i in val):
        for ref in (lambda u: u, lambda u: round(u, 2)):    # a tela mostra o preço do pedido com 2 casas
            if abs(bruto - desconto + acrescimo - sum(linhas[i][0] * ref(linhas[i][1]) for i in val)) <= 0.05:
                return [linhas[i][1] if i in val else b for i, b in enumerate(final)]
    tot = [linhas[i][0] * linhas[i][2] for i in val]
    for valor, sinal in ((desconto, 1), (acrescimo, -1)):
        dif = [linhas[i][0] * abs(linhas[i][2] - linhas[i][1])
               if linhas[i][1] and sinal * (linhas[i][2] - linhas[i][1]) > TOL else 0 for i in val]
        usa = min(valor, sum(dif))
        if usa > 0:
            tot = [t - sinal * e * usa / sum(dif) for t, e in zip(tot, dif)]
        resto = valor - usa
        if resto > 0 and sum(tot) > 0:
            base = sum(tot)
            tot = [t - sinal * t * resto / base for t in tot]
    for i, t in zip(val, tot):
        final[i] = round(max(t, 0) / linhas[i][0], 6)
    return final


def _acrescimos_form(form):
    """Acréscimos digitados na tela: [{desc, valor}], só os que têm valor."""
    out = []
    for desc, valor in zip(form.getlist('acr_desc'), form.getlist('acr_valor')):
        v = _f(valor)
        if v and v > 0:
            out.append({'desc': desc.strip()[:40] or 'Outras despesas', 'valor': round(v, 2)})
    return out


def _acrescimos(ped):
    return json.loads(ped['acrescimos_nf']) if ped['acrescimos_nf'] else []


def _separar_restante(db, ped, itens, chegou, quem, agora):
    """2ª nota: o que não veio vai para um novo pedido "aguardando entrega"; este fica só com o que chegou.
    Devolve o número do novo pedido (ou None se não sobrou nada)."""
    falta = [it for it in itens if (it['qtd_pedida'] or 0) - chegou[it['id']] > TOL]
    if not falta:
        return None
    pid = ped['id']
    obs = f'Restante do pedido #{pid} (outra nota)' + (f' · {ped["obs"]}' if ped['obs'] else '')
    novo = db.execute("""INSERT INTO oc_pedidos (tipo, fornecedor, data_pedido, data_prevista, obs)
                         VALUES (?,?,?,?,?)""",
                      (ped['tipo'], ped['fornecedor'], ped['data_pedido'], ped['data_prevista'], obs)).lastrowid
    for it in falta:
        veio = chegou[it['id']]
        resto = round(it['qtd_pedida'] - veio, 4)
        iid = db.execute("""INSERT INTO oc_itens (pedido_id, ref_id, nome, unidade, qtd_pedida, preco_unit)
                            VALUES (?,?,?,?,?,?)""",
                         (novo, it['ref_id'], it['nome'], it['unidade'], resto, it['preco_unit'])).lastrowid
        partes = {d: x['qtd_pedida'] or 0 for d, x in it['dist'].items()}
        if it['a_dividir'] > TOL:
            partes[None] = it['a_dividir']
        fica = _dividir(veio, partes)
        for d, q in partes.items():
            if d is None:
                continue
            if q - fica[d] > TOL:
                db.execute('INSERT INTO oc_distrib (item_id, destino, qtd_pedida) VALUES (?,?,?)', (iid, d, q - fica[d]))
            if fica[d] > TOL:
                db.execute('UPDATE oc_distrib SET qtd_pedida=? WHERE item_id=? AND destino=?', (fica[d], it['id'], d))
            else:
                db.execute('DELETE FROM oc_distrib WHERE item_id=? AND destino=?', (it['id'], d))
        if veio > TOL:
            db.execute('UPDATE oc_itens SET qtd_pedida=? WHERE id=?', (veio, it['id']))
        else:
            db.execute('DELETE FROM oc_itens WHERE id=?', (it['id'],))
    for p, ev in ((pid, f'Recebimento parcial: o restante foi para o pedido #{novo}'),
                  (novo, f'Criado com o restante do pedido #{pid}')):
        db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                   (p, ev, quem, None, None, agora))
    return novo


def init_tables(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS oc_pedidos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,
            fornecedor TEXT NOT NULL,
            data_pedido TEXT,
            data_prevista TEXT,
            status TEXT NOT NULL DEFAULT 'aberto',
            obs TEXT,
            nf_numero TEXT,
            recebido_por TEXT,
            recebido_em TEXT,
            obs_recebimento TEXT,
            separado_por TEXT,
            separado_em TEXT,
            criado_em TEXT DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS oc_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER NOT NULL REFERENCES oc_pedidos(id) ON DELETE CASCADE,
            ref_id INTEGER,
            nome TEXT NOT NULL,
            unidade TEXT,
            qtd_pedida REAL NOT NULL DEFAULT 0,
            preco_unit REAL,
            qtd_recebida REAL,
            preco_nf REAL,
            obs_conf TEXT,
            revisado INTEGER NOT NULL DEFAULT 0,
            revisado_em TEXT,
            obs_revisao TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_exclusoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER, tipo TEXT, fornecedor TEXT, data_pedido TEXT, data_prevista TEXT,
            status TEXT, total REAL, n_itens INTEGER, itens_json TEXT, nf_numero TEXT,
            recebido_por TEXT, separado_por TEXT, estoque_desfeito INTEGER DEFAULT 0,
            excluido_por TEXT, motivo TEXT, excluido_em TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_sep_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER, item_id INTEGER, rodada INTEGER, destino TEXT, qtd REAL, por TEXT, em TEXT, obs TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_envios (
            id INTEGER PRIMARY KEY AUTOINCREMENT, pdv TEXT, status TEXT DEFAULT 'espera',
            montado_por TEXT, montado_em TEXT, conferido_por TEXT, conferido_em TEXT, obs TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_envio_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT, envio_id INTEGER, pedido_id INTEGER, item_id INTEGER,
            nome TEXT, unidade TEXT, qtd REAL, qtd_conferida REAL, qtd_falta REAL, falta_acao TEXT,
            resolvido_por TEXT, resolvido_em TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_fluxo (
            id INTEGER PRIMARY KEY AUTOINCREMENT, em TEXT, por TEXT, pdv TEXT, pedido_id INTEGER, item_id INTEGER,
            nome TEXT, unidade TEXT, qtd REAL, de TEXT, para TEXT, envio_id INTEGER, obs TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_historico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER, evento TEXT, por TEXT, motivo TEXT, detalhe TEXT, em TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_forn_extra (
            tipo TEXT NOT NULL, ref_id INTEGER NOT NULL, fornecedor TEXT NOT NULL,
            PRIMARY KEY (tipo, ref_id, fornecedor)
        );
        CREATE TABLE IF NOT EXISTS oc_referencia (
            pdv TEXT NOT NULL,
            produto TEXT NOT NULL,
            planograma REAL,
            semana REAL,
            PRIMARY KEY (pdv, produto)
        );
        CREATE TABLE IF NOT EXISTS oc_referencia_info (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            fonte TEXT,
            atualizado_em TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_precos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL, ref_id INTEGER NOT NULL, nome TEXT, unidade TEXT,
            preco_anterior REAL, preco_novo REAL NOT NULL, fornecedor TEXT,
            pedido_id INTEGER, origem TEXT, em TEXT
        );
        CREATE TABLE IF NOT EXISTS oc_distrib (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES oc_itens(id) ON DELETE CASCADE,
            destino TEXT NOT NULL,
            qtd_pedida REAL NOT NULL DEFAULT 0,
            qtd_separada REAL
        );
    ''')
    cols = [r[1] for r in db.execute('PRAGMA table_info(oc_itens)').fetchall()]
    if 'destino_entrada' not in cols:
        db.execute('ALTER TABLE oc_itens ADD COLUMN destino_entrada TEXT')
    # separação por produto (parcial): quando/quem separou, avaria e consumo interno baixados da Central
    for c, t in (('sep_em', 'TEXT'), ('sep_por', 'TEXT'), ('qtd_avaria', 'REAL'), ('qtd_consumo', 'REAL'),
                 ('obs_baixa', 'TEXT'), ('preco_bruto', 'REAL'), ('qtd_ajuste', 'REAL'), ('revisado_por', 'TEXT')):   # preco_bruto = impresso na nota; preco_nf = já com o desconto e os acréscimos
        if c not in cols:
            db.execute(f'ALTER TABLE oc_itens ADD COLUMN {c} {t}')
    # configurações do módulo (ex.: senha de quem aprova divergência de compra, guardada só como hash)
    db.execute('CREATE TABLE IF NOT EXISTS oc_config (chave TEXT PRIMARY KEY, valor TEXT)')
    # outro fornecedor do produto: preço combinado/cotado com ele e quando foi informado
    cols = [r[1] for r in db.execute('PRAGMA table_info(oc_forn_extra)').fetchall()]
    for c, t in (('preco', 'REAL'), ('em', 'TEXT')):
        if c not in cols:
            db.execute(f'ALTER TABLE oc_forn_extra ADD COLUMN {c} {t}')
    if 'desconto_nf' not in [r[1] for r in db.execute('PRAGMA table_info(oc_pedidos)').fetchall()]:
        db.execute('ALTER TABLE oc_pedidos ADD COLUMN desconto_nf REAL')
    if 'acrescimos_nf' not in [r[1] for r in db.execute('PRAGMA table_info(oc_pedidos)').fetchall()]:
        db.execute('ALTER TABLE oc_pedidos ADD COLUMN acrescimos_nf TEXT')   # JSON [{desc, valor}]: IPI, frete...
    # separação por PDV: o que já saiu de cada PDV e o que está reservado (pendente) para ele
    cols = [r[1] for r in db.execute('PRAGMA table_info(oc_distrib)').fetchall()]
    for c, t in (('qtd_reservada', 'REAL'), ('sep_em', 'TEXT'), ('sep_por', 'TEXT')):
        if c not in cols:
            db.execute(f'ALTER TABLE oc_distrib ADD COLUMN {c} {t}')
    # 23/12/2026: as sobras do #12 (Ouro Branco e Sonho de Valsa) zeradas sem destino conhecido tinham ido
    # como consumo interno; o usuário pediu que virassem ajuste de inventário (roda uma vez só)
    for l in db.execute("""SELECT id, item_id, qtd FROM oc_sep_log WHERE destino='Consumo interno'
                           AND obs LIKE '%zerada a pedido do Antonio em 23/12%'""").fetchall():
        db.execute('''UPDATE oc_itens SET qtd_consumo=NULLIF(ROUND(COALESCE(qtd_consumo,0)-?,4),0),
                      qtd_ajuste=ROUND(COALESCE(qtd_ajuste,0)+?,4),
                      obs_baixa=REPLACE(obs_baixa, 'Sobra usada/distribuída sem envio para PDV', 'Ajuste de inventário: sobra sem destino conhecido')
                      WHERE id=?''', (l[2], l[2], l[1]))
        db.execute("UPDATE oc_sep_log SET destino='Ajuste de inventário', obs='Ajuste de inventário: sobra sem destino conhecido (zerada a pedido do Antonio em 23/12)' WHERE id=?", (l[0],))
    # 24/12/2026: o nome da nota de inventário #20 foi gravado com o acento codificado errado
    db.execute("UPDATE oc_pedidos SET fornecedor='Contagem de inventário 24/12' WHERE fornecedor='Contagem de invent%E1rio 24/12'")
    db.execute("UPDATE oc_pedidos SET fornecedor='Contagem de inventário 29/12' WHERE fornecedor='Contagem de invent%E1rio 29/12'")
    for tab, col in (('oc_pedidos', 'recebido_por'), ('oc_historico', 'por')):
        db.execute(f"UPDATE {tab} SET {col}='Antonio (lançado pelo Estag)' WHERE {col}='Antonio (lan%E7ado pelo Estag)'")
    # 29/12/2026: cadastrado em Açaí por engano; os outros sabores já estão em Sorvetes
    db.execute("UPDATE estoque_revenda SET categoria='Sorvetes' WHERE nome='SORVETE GELLA SHOW TORTA DE LIMÃO' AND categoria='Açaí'")
    _iniciar_fluxo(db)
    db.commit()
    _iniciar_precos(db)
    _iniciar_packs(db)
    if not db.execute('SELECT 1 FROM oc_forn_extra LIMIT 1').fetchone():
        # os bombons da Mondelez também são comprados na Salvador News (17/12)
        db.execute('''INSERT OR IGNORE INTO oc_forn_extra (tipo, ref_id, fornecedor)
                      SELECT 'revenda', id, 'Salvador News' FROM estoque_revenda
                      WHERE pdv='Central' AND nome IN ('SONHO DE VALSA - 20g', 'OURO BRANCO - 20g')''')
        db.commit()


def _dest_form(tipo):
    return ['Compra'] if tipo == 'insumos' else DESTINOS[tipo]


def _divergente(it):
    if it['qtd_recebida'] is None:
        return False
    if abs((it['qtd_recebida'] or 0) - (it['qtd_pedida'] or 0)) > TOL:
        return True
    if it['preco_nf'] is not None and it['preco_unit'] is not None \
            and abs(it['preco_nf'] - it['preco_unit']) > TOL:
        return True
    return False


def contar_divergencias(db):
    try:
        rows = db.execute('''SELECT i.* FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                             WHERE p.status!='aberto' AND i.revisado=0''').fetchall()
    except Exception:
        return 0
    return sum(1 for r in rows if _divergente(r))


def _saldo_livre(db, todos=False):
    """Saldo que está na Central sem PDV planejado, um registro por produto:
    [{nome, unidade, livre, notas: [{id, fornecedor, qtd, dias, feito}]}]. livre = estoque da Central menos o que já
    está planejado e ainda não foi separado (o reservado já saiu do estoque)."""
    dist = {}
    for d in db.execute("""SELECT d.* FROM oc_distrib d JOIN oc_itens i ON i.id=d.item_id JOIN oc_pedidos p ON p.id=i.pedido_id
                           WHERE p.status NOT IN ('aberto','ajustado') AND p.tipo!='insumos' AND d.destino!='Central'""").fetchall():
        dist.setdefault(d['item_id'], []).append(d)
    prods, hoje = {}, datetime.now().date()
    for r in db.execute("""SELECT i.*, p.tipo, p.fornecedor, p.status, p.recebido_em, e.estoque_atual AS central
                           FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                           LEFT JOIN estoque_revenda e ON e.id=i.ref_id AND p.tipo='revenda'
                           WHERE p.status NOT IN ('aberto','ajustado') AND p.tipo!='insumos' AND i.qtd_recebida>?
                           ORDER BY p.recebido_em, p.id""", (TOL,)).fetchall():
        ds, feito = dist.get(r['id'], []), bool(r['sep_em'] or r['status'] == 'separado')
        ini = feito or any(d['sep_em'] or d['qtd_reservada'] is not None for d in ds)
        plano = 0 if ini else sum(d['qtd_pedida'] or 0 for d in ds)
        saiu = sum((d['qtd_separada'] or 0) + (d['qtd_reservada'] or 0) for d in ds) if ini else 0
        g = prods.setdefault((r['tipo'], r['ref_id'] or r['nome']), {'nome': r['nome'], 'unidade': r['unidade'],
                             'tipo': r['tipo'], 'ref_id': r['ref_id'], 'central': r['central'], 'plano': 0, 'notas': []})
        g['plano'] += plano
        q = round(r['qtd_recebida'] - plano - saiu - (r['qtd_avaria'] or 0) - (r['qtd_consumo'] or 0)
                  - (r['qtd_ajuste'] or 0), 4)
        if q > TOL:
            try:
                dias = (hoje - datetime.strptime((r['recebido_em'] or '')[:10], '%Y-%m-%d').date()).days
            except ValueError:
                dias = 0
            g['notas'].append({'id': r['pedido_id'], 'item_id': r['id'], 'fornecedor': r['fornecedor'], 'qtd': q, 'dias': dias, 'feito': feito})
    if todos:
        return prods
    out = []
    for g in prods.values():
        da_nota = sum(n['qtd'] for n in g['notas'])
        # revenda: vale o estoque real da Central (se já foi baixado por outro caminho, não aparece); café: o que as notas deixaram
        g['livre'] = round(da_nota if g['central'] is None else g['central'] - g['plano'], 4)
        if da_nota > TOL and g['livre'] > TOL:
            out.append(g)
    return sorted(out, key=lambda g: (g['nome'] or '').upper())


def _sem_nota(db):
    """Estoque de revenda da Central sem nota aberta por trás (saldo digitado direto na tela da Central):
    [(produto, quantidade)]. Sem nota, o produto não aparece para separar nem reservar."""
    livres, out = _saldo_livre(db, todos=True), []
    for r in db.execute("""SELECT id, nome, unidade, categoria, estoque_atual, preco FROM estoque_revenda
                           WHERE pdv='Central' AND COALESCE(estoque_atual,0)>0 ORDER BY categoria, nome""").fetchall():
        g = livres.get(('revenda', r['id']))
        ja = sum(n['qtd'] for n in g['notas']) + g['plano'] if g else 0   # já coberto por outra nota
        q = round(r['estoque_atual'] - ja, 4)
        if q > TOL:
            out.append((r, q))
    return out


def _txt_central(pares):
    """[(qtd, unidade)] → '9 pct' / '12 un + 9 pct': o que a nota ainda deixa na Central."""
    soma = {}
    for q, u in pares:
        if q and q > TOL:
            soma[u or 'un'] = soma.get(u or 'un', 0) + q
    return ' + '.join(f"{('%g' % round(q, 3)).replace('.', ',')} {u}" for u, q in soma.items())


def _na_central_por_pedido(db):
    """pedido_id → texto do saldo que ficou na Central (mesmo cálculo do quadro "sem planejado")."""
    pares = {}
    for g in _saldo_livre(db):
        for n in g['notas']:
            pares.setdefault(n['id'], []).append((n['qtd'], g['unidade']))
    return {pid: t for pid, t in ((pid, _txt_central(v)) for pid, v in pares.items()) if t}


def _produtos(db, tipo):
    if tipo == 'insumos':
        rows = db.execute('''SELECT id, nome, unidade_compra AS unidade, preco_compra AS preco,
                                    fornecedor FROM insumos
                             WHERE produto_vinculado_id IS NULL ORDER BY nome COLLATE NOCASE''').fetchall()
    elif tipo == 'cafe':
        return _com_ultimo(db, tipo, [{'id': i + 1, 'nome': x['nome'], 'unidade': 'pct', 'fornecedor': 'Nestlé',
                                       'preco': _preco_cadastro(db, 'cafe', i + 1)[0]} for i, x in enumerate(CAFE_INS)])
    else:
        rows = db.execute('''SELECT id, nome, unidade, preco, fornecedor FROM estoque_revenda
                             WHERE pdv='Central' AND ativo=1 ORDER BY nome COLLATE NOCASE''').fetchall()
        refs = {}
        for r in db.execute('SELECT * FROM oc_referencia').fetchall():
            refs.setdefault(r['produto'], {})[r['pdv']] = [r['planograma'], r['semana']]
        out = [dict(r) for r in rows]
        packs = _packs(db, tipo)
        for d in out:
            d['pack'] = packs.get(d['id'])
            if d['nome'] in refs:
                d['ref'] = refs[d['nome']]
        return _com_ultimo(db, tipo, out)
    return _com_ultimo(db, tipo, [dict(r) for r in rows])


def _com_ultimo(db, tipo, prods):
    """Junta a cada produto a última mudança de preço (para sinalizar se subiu ou desceu)."""
    ult = {}
    for r in db.execute('SELECT * FROM oc_precos WHERE tipo=? ORDER BY id', (tipo,)).fetchall():
        ult[r['ref_id']] = [r['preco_anterior'], r['preco_novo'], r['em']]
    for p in prods:
        if p['id'] in ult:
            p['mud'] = ult[p['id']]
    return _com_fornecedores(db, tipo, prods)


def _com_fornecedores(db, tipo, prods):
    """Um produto pode ser comprado de vários fornecedores: o do cadastro, os de pedidos já feitos
    e os marcados em oc_forn_extra. p['forns'] = {fornecedor: último preço pago a ele (ou None)}."""
    pagos, extras, antes, quando = {}, {}, {}, {}
    for r in db.execute('''SELECT i.ref_id, p.fornecedor, COALESCE(i.preco_nf, i.preco_unit),
                                  COALESCE(p.recebido_em, p.data_pedido, p.criado_em) FROM oc_itens i
                           JOIN oc_pedidos p ON p.id=i.pedido_id
                           WHERE p.tipo=? AND i.ref_id IS NOT NULL AND p.fornecedor!='' ORDER BY p.id, i.id''', (tipo,)):
        d = pagos.setdefault(r[0], {})
        if r[2] is not None or r[1] not in d:
            d[r[1]] = r[2]
            quando[(r[0], r[1])] = r[3] or ''
    for r in db.execute('SELECT ref_id, fornecedor, preco, em FROM oc_forn_extra WHERE tipo=?', (tipo,)):
        extras.setdefault(r[0], []).append((r[1], r[2], r[3] or ''))
    for r in db.execute('SELECT ref_id, preco_anterior, preco_novo, fornecedor FROM oc_precos WHERE tipo=? ORDER BY id', (tipo,)):
        antes.setdefault(r[0], []).append(r)   # mudanças do preço do cadastro, da mais antiga à mais nova
    for p in prods:
        forns = dict(pagos.get(p['id'], {}))
        for f, preco, em in extras.get(p['id'], []):
            # preço informado no cadastro do fornecedor vale se for mais novo que a última compra dele
            if preco is not None and (forns.get(f) is None or em >= quando.get((p['id'], f), '')):
                forns[f] = preco
            else:
                forns.setdefault(f, None)
        padrao = p.get('fornecedor')
        if padrao and forns.get(padrao) is None:
            # se a última mudança do preço do cadastro veio de outro fornecedor, o do principal é
            # o último que ele mesmo definiu (ou o de antes das compras)
            forns[padrao] = p.get('preco')
            hist = antes.get(p['id'], [])
            igual = lambda a, b: (a or '').strip().upper() == (b or '').strip().upper()
            if hist and not igual(hist[-1]['fornecedor'], padrao) and p.get('preco') is not None \
                    and abs((hist[-1]['preco_novo'] or 0) - p['preco']) < 0.005:
                forns[padrao] = next((h['preco_novo'] for h in reversed(hist) if igual(h['fornecedor'], padrao)),
                                     hist[0]['preco_anterior'] or p.get('preco'))
        p['forns'] = forns
    return prods


def fornecedores_revenda(db, ref_id):
    """Fornecedores de um produto de revenda: o principal (cadastro), os outros informados à mão
    e os de pedidos já feitos, com o preço informado e o último preço pago a cada um."""
    prod = db.execute('SELECT id, nome, unidade, preco, fornecedor FROM estoque_revenda WHERE id=?', (ref_id,)).fetchone()
    if not prod:
        return None
    out = {}

    def linha(f):
        return out.setdefault(f.strip().upper(), {'fornecedor': f.strip(), 'principal': False, 'extra': False,
                                                  'preco': None, 'em': None, 'pago': None, 'pago_em': None, 'pedido': None})
    if prod['fornecedor']:
        l = linha(prod['fornecedor']); l['principal'] = True; l['preco'] = prod['preco']
    for r in db.execute("SELECT fornecedor, preco, em FROM oc_forn_extra WHERE tipo='revenda' AND ref_id=?", (ref_id,)):
        l = linha(r['fornecedor']); l['extra'] = True
        if not l['principal']:
            l['preco'], l['em'] = r['preco'], r['em']
    for r in db.execute("""SELECT p.id, p.fornecedor, COALESCE(i.preco_nf, i.preco_unit) AS pr,
                                  COALESCE(p.recebido_em, p.data_pedido) AS em
                           FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                           WHERE p.tipo='revenda' AND i.ref_id=? AND p.fornecedor!='' ORDER BY p.id""", (ref_id,)):
        l = linha(r['fornecedor'])
        if r['pr'] is not None:
            l['pago'], l['pago_em'], l['pedido'] = r['pr'], r['em'], r['id']
    # preço que o Pedido de Revenda usa para cada fornecedor (mesma regra da tela do pedido)
    forns = _com_fornecedores(db, 'revenda', [dict(prod)])[0]['forns']
    for k, v in forns.items():
        if k and k.strip():
            linha(k)['vale'] = v
    lst = sorted(out.values(), key=lambda l: (not l['principal'], l['fornecedor'].upper()))
    return {'id': prod['id'], 'nome': prod['nome'], 'unidade': prod['unidade'], 'fornecedores': lst}


def contar_fornecedores(db):
    """{id do produto de revenda: nº de fornecedores}"""
    n = {}
    for r in db.execute("""SELECT id, UPPER(TRIM(fornecedor)) FROM estoque_revenda WHERE pdv='Central' AND COALESCE(fornecedor,'')!=''
                           UNION SELECT ref_id, UPPER(TRIM(fornecedor)) FROM oc_forn_extra WHERE tipo='revenda'
                           UNION SELECT i.ref_id, UPPER(TRIM(p.fornecedor)) FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                                 WHERE p.tipo='revenda' AND i.ref_id IS NOT NULL AND p.fornecedor!=''"""):
        n[r[0]] = n.get(r[0], 0) + 1
    return n


def _categorias(db, tipo):
    if tipo == 'cafe':
        return []
    if tipo == 'revenda':
        sql = "SELECT DISTINCT categoria FROM estoque_revenda WHERE pdv='Central' AND categoria IS NOT NULL"
    else:
        sql = "SELECT DISTINCT categoria FROM insumos WHERE categoria IS NOT NULL AND categoria!=''"
    return sorted({r[0] for r in db.execute(sql).fetchall()}, key=str.lower)


def _cafe_ins(ref_id):
    return CAFE_INS[ref_id - 1] if ref_id and 0 < ref_id <= len(CAFE_INS) else None


def _obs_cafe(pid, separacao=False):
    return f'Pedido de compra #{pid}' + (' - separação' if separacao else '')


def _forn_oc(db):
    return [r[0] for r in db.execute("SELECT DISTINCT fornecedor FROM oc_pedidos WHERE fornecedor!=''").fetchall()]


def _carregar(db, pid):
    ped = db.execute('SELECT * FROM oc_pedidos WHERE id=?', (pid,)).fetchone()
    if not ped:
        return None, []
    itens = []
    for it in db.execute('SELECT * FROM oc_itens WHERE pedido_id=? ORDER BY id', (pid,)).fetchall():
        d = dict(it)
        d['dist'] = {r['destino']: dict(r) for r in
                     db.execute('SELECT * FROM oc_distrib WHERE item_id=?', (it['id'],)).fetchall()}
        d['a_dividir'] = round((d['qtd_pedida'] or 0) - sum(x['qtd_pedida'] or 0 for x in d['dist'].values()), 4)
        d['total_pedido'] = (d['qtd_pedida'] or 0) * (d['preco_unit'] or 0)
        d['total_nf'] = (None if d['qtd_recebida'] is None else
                         (d['qtd_recebida'] or 0) * (d['preco_nf'] if d['preco_nf'] is not None
                                                     else (d['preco_unit'] or 0)))
        d['bruto'] = d['preco_bruto'] if d['preco_bruto'] is not None else d['preco_nf']
        d['div_qtd'] = d['qtd_recebida'] is not None and abs((d['qtd_recebida'] or 0) - d['qtd_pedida']) > TOL
        d['div_preco'] = (d['preco_nf'] is not None and d['preco_unit'] is not None
                          and abs(d['preco_nf'] - d['preco_unit']) > TOL)
        d['enviado'] = sum((x['qtd_separada'] or 0) for k, x in d['dist'].items() if k != 'Central')
        d['reservado'] = sum((x['qtd_reservada'] or 0) for k, x in d['dist'].items() if k != 'Central')
        # tudo que já saiu do saldo da Central por esta nota (a reserva de um PDV também sai)
        d['saida'] = round(d['enviado'] + d['reservado'] + (d.get('qtd_avaria') or 0) + (d.get('qtd_consumo') or 0)
                          + (d.get('qtd_ajuste') or 0), 4)
        # o que desta nota ainda está livre na Central
        d['saldo'] = round((d['qtd_recebida'] or 0) - d['saida'], 4)
        # separação começada (por inteiro ou só para alguns PDVs)
        d['iniciado'] = bool(d['sep_em']) or any(x['sep_em'] or x['qtd_reservada'] is not None for x in d['dist'].values())
        itens.append(d)
    return ped, itens


def _por_categoria(db, tipo, itens):
    """Põe it['cat'] (categoria do cadastro de revenda) e ordena por categoria e nome, só para exibir."""
    if tipo != 'revenda':
        return itens
    cats = {r[0]: r[1] for r in db.execute("SELECT id, categoria FROM estoque_revenda WHERE pdv='Central'").fetchall()}
    for it in itens:
        ref = it['its'][0]['ref_id'] if 'its' in it else it['ref_id']
        it['cat'] = (cats.get(ref) or '').strip() or 'Sem categoria'
    return sorted(itens, key=lambda it: (it['cat'] == 'Sem categoria', _sem_acento(it['cat']), _sem_acento(it['nome'])))


def _linhas_por_categoria(db, linhas):
    """O mesmo para listas que misturam notas de revenda e de café (reservado por PDV e folha)."""
    cats = {r[0]: r[1] for r in db.execute("SELECT id, categoria FROM estoque_revenda WHERE pdv='Central'").fetchall()}
    for l in linhas:
        tipo = l['ped']['tipo'] if 'ped' in l else l['tipo']
        l['cat'] = 'Café' if tipo == 'cafe' else (cats.get(l['ref_id']) or '').strip() or 'Sem categoria'
    return sorted(linhas, key=lambda l: (l['cat'] == 'Sem categoria', _sem_acento(l['cat']), _sem_acento(l['nome'])))


def _sem_acento(s):
    return ''.join(c for c in unicodedata.normalize('NFD', (s or '').upper()) if not unicodedata.combining(c))


def _planejar(it, pdvs):
    """plan = o que foi pedido para cada PDV (sem divisão = 0); sug = valor inicial do campo editável."""
    it['sug'], it['plan'] = {}, {}
    for d in pdvs:
        dist = it['dist'].get(d)
        it['plan'][d] = (dist['qtd_pedida'] or 0) if dist else 0
        # começa com o planejado (o "Fica na Central" fica vermelho se passar do que chegou)
        if dist and dist['qtd_separada'] is not None:
            it['sug'][d] = dist['qtd_separada']
        elif dist and dist['qtd_reservada'] is not None:
            it['sug'][d] = dist['qtd_reservada']
        else:
            # (inclui o PDV cuja reserva foi desfeita: volta a sugerir o planejado)
            it['sug'][d] = it['plan'][d]


# Fluxo: cada mudança de etapa de um produto de um PDV (pedido do usuário em 29/12/2026)
FLUXO = {'central': 'Central', 'asep': 'A separar', 'reservado': 'Reservado', 'espera': 'Em espera', 'pendente': 'Pendente',
         'concluida': 'Concluída', 'cancelada': 'Cancelada', 'ajustada': 'Ajustada', 'excluida': 'Nota excluída'}


def _fluxo(db, agora, quem, pdv, pid, iid, nome, unidade, q, de, para, eid=None, obs=None):
    if q is not None and q > TOL:
        db.execute("""INSERT INTO oc_fluxo (em, por, pdv, pedido_id, item_id, nome, unidade, qtd, de, para, envio_id, obs)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (agora, quem, pdv, pid, iid, nome, unidade, round(q, 4), de, para, eid, obs))


def _origem(dist):
    """De onde sai o que ainda não foi reservado: do planejado da nota ("A separar") ou do saldo da Central."""
    d = dist or {}
    return 'asep' if d.get('qtd_reservada') is None and not d.get('sep_em') and (d.get('qtd_pedida') or 0) > TOL else 'central'


def _iniciar_fluxo(db):
    """Uma vez só: monta o fluxo das folhas que já existiam. A etapa anterior delas não era registrada (de = NULL)."""
    if db.execute("SELECT 1 FROM oc_config WHERE chave='fluxo_inicial'").fetchone():
        return
    velho = 'registro montado a partir da folha'
    ls = [dict(r) for r in db.execute("""SELECT l.*, e.pdv, e.status, e.montado_por, e.montado_em, e.conferido_por, e.conferido_em
                                         FROM oc_envio_itens l JOIN oc_envios e ON e.id=l.envio_id""").fetchall()]
    movs = []
    for l in ls:
        def mov(em, por, q, de, para):
            movs.append((em or '', l['id'], (em, por, l['pdv'], l['pedido_id'], l['item_id'], l['nome'], l['unidade'], q, de, para,
                                             l['envio_id'], velho)))
        mov(l['montado_em'], l['montado_por'], l['qtd'], None, 'espera')
        falta = l['qtd_falta'] or 0
        if l['status'] in ('concluida', 'pendente'):
            depois = falta > TOL and (l['falta_acao'] == 'depois' or (l['resolvido_em'] or '') > (l['conferido_em'] or ''))
            mov(l['conferido_em'], l['conferido_por'], round(l['qtd'] - falta, 4), 'espera', 'concluida')
            mov(l['conferido_em'], l['conferido_por'], falta, 'espera', 'pendente' if depois else 'central')
            if depois and l['resolvido_em']:
                mov(l['resolvido_em'], l['resolvido_por'], falta, 'pendente', 'central' if l['falta_acao'] == 'central' else 'concluida')
        elif l['status'] in ('cancelada', 'ajustada'):
            mov(l['conferido_em'], l['conferido_por'], l['qtd'], 'espera', 'central' if l['status'] == 'cancelada' else 'ajustada')
    for em, _, m in sorted(movs, key=lambda x: (x[0], x[1])):
        _fluxo(db, m[0], m[1], *m[2:7], m[7], m[8], m[9], m[10], m[11])
    db.execute("INSERT INTO oc_config (chave, valor) VALUES ('fluxo_inicial', ?)", (datetime.now().strftime('%Y-%m-%d %H:%M'),))


def _envio_add(db, pdv, pid, it, q, quem, agora, reserva=0, de='central'):
    """Põe o que acabou de ser montado para um PDV na separação "Em espera" dele (uma por PDV a cada montagem)."""
    if q <= TOL:
        return
    e = db.execute("""SELECT id FROM oc_envios WHERE pdv=? AND status='espera' AND montado_em=? AND montado_por=?""",
                   (pdv, agora, quem)).fetchone()
    eid = e[0] if e else db.execute("INSERT INTO oc_envios (pdv, status, montado_por, montado_em) VALUES (?,'espera',?,?)",
                                    (pdv, quem, agora)).lastrowid
    try:
        from flask import g
        if eid not in g.setdefault('oc_envios_criados', []):
            g.oc_envios_criados.append(eid)
    except RuntimeError:
        pass
    l = db.execute('SELECT id FROM oc_envio_itens WHERE envio_id=? AND item_id=?', (eid, it['id'])).fetchone()
    if l:
        db.execute('UPDATE oc_envio_itens SET qtd=ROUND(qtd+?,4) WHERE id=?', (q, l[0]))
    else:
        db.execute('INSERT INTO oc_envio_itens (envio_id, pedido_id, item_id, nome, unidade, qtd) VALUES (?,?,?,?,?,?)',
                   (eid, pid, it['id'], it['nome'], it['unidade'], round(q, 4)))
    r = min(reserva, q)       # parte que estava reservada; o resto sai do planejado ou do saldo da Central
    _fluxo(db, agora, quem, pdv, pid, it['id'], it['nome'], it['unidade'], r, 'reservado', 'espera', eid)
    _fluxo(db, agora, quem, pdv, pid, it['id'], it['nome'], it['unidade'], q - r, de, 'espera', eid)


def _envios_criados(db, quem, agora):
    """Folhas em que esta requisição pôs produtos."""
    from flask import g
    ids = g.get('oc_envios_criados') or []
    return [f'{db.execute("SELECT pdv FROM oc_envios WHERE id=?", (i,)).fetchone()[0]} #{i}' for i in ids]


def _envio_devolver(db, eid, pdv, pid, iid, q, quem, agora, motivo, de='espera'):
    """Volta para o saldo livre da Central uma quantidade que estava numa separação (falta ou cancelamento)."""
    if q <= TOL:
        return
    ped = db.execute('SELECT tipo FROM oc_pedidos WHERE id=?', (pid,)).fetchone()
    it = db.execute('SELECT ref_id FROM oc_itens WHERE id=?', (iid,)).fetchone()
    li = db.execute('SELECT nome, unidade FROM oc_envio_itens WHERE envio_id=? AND item_id=?', (eid, iid)).fetchone()
    _fluxo(db, agora, quem, pdv, pid, iid, li['nome'], li['unidade'], q, de, 'central', eid, motivo)
    db.execute('UPDATE oc_distrib SET qtd_separada=ROUND(COALESCE(qtd_separada,0)-?,4) WHERE item_id=? AND destino=?',
               (q, iid, pdv))
    if ped and ped['tipo'] == 'revenda' and it and it['ref_id']:
        db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)+? WHERE id=?', (q, it['ref_id']))
    if ped and ped['tipo'] == 'cafe' and it and _cafe_ins(it['ref_id']):
        ins = _cafe_ins(it['ref_id'])
        db.execute("""INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs) VALUES (?,?,?,?,?,?)""",
                   (agora[:10], 'Central', pdv, ins['nome'], -round(q * ins['tam_kg'], 4), _obs_cafe(pid, True)))
    rodada = db.execute('SELECT COALESCE(MAX(rodada),1)+1 FROM oc_sep_log WHERE item_id=?', (iid,)).fetchone()[0]
    db.execute("""INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs) VALUES (?,?,?,?,?,?,?,?)""",
               (pid, iid, rodada, pdv, -q, quem, agora, f'Separação #{eid}: {motivo} (voltou para a Central)'))


def _separar_item(db, ped, it, qs, agora_ok, avaria, consumo, obs, quem, agora):
    """Grava a separação de um produto de uma nota. qs = quantidade por PDV ainda não separado;
    agora_ok = PDVs marcados com ✔ (os outros com quantidade ficam reservados). Devolve os textos das reservas."""
    iid, reservados = it['id'], []
    rodada = db.execute('SELECT COALESCE(MAX(rodada),0)+1 FROM oc_sep_log WHERE item_id=?', (iid,)).fetchone()[0]
    ins = _cafe_ins(it['ref_id']) if ped['tipo'] == 'cafe' else None

    def _cafe_mov(origem, local, q):
        if ins and abs(q) > TOL:
            db.execute("""INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                          VALUES (?,?,?,?,?,?)""",
                       (agora[:10], origem, local, ins['nome'], round(q * ins['tam_kg'], 4), _obs_cafe(ped['id'], True)))
    falta, saida = 0, it['enviado'] + avaria + consumo + (it['qtd_ajuste'] or 0)   # o ajuste de inventário não é editado aqui
    for d, q in qs.items():
        dist = it['dist'].get(d)
        antes = (dist or {}).get('qtd_reservada') or 0
        sep = d in agora_ok
        if not dist:
            if q <= TOL:
                continue
            did = db.execute('INSERT INTO oc_distrib (item_id, destino, qtd_pedida) VALUES (?,?,0)', (iid, d)).lastrowid
        else:
            did = dist['id']
        if sep:
            db.execute('UPDATE oc_distrib SET qtd_separada=?, qtd_reservada=NULL, sep_em=?, sep_por=? WHERE id=?',
                       (q, agora, quem, did))
            _envio_add(db, d, ped['id'], it, q - ((dist or {}).get('qtd_separada') or 0), quem, agora, antes, _origem(dist))
            _fluxo(db, agora, quem, d, ped['id'], iid, it['nome'], it['unidade'], antes - q, 'reservado', 'central')
            db.execute("""INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs)
                          VALUES (?,?,?,?,?,?,?,NULL)""", (ped['id'], iid, rodada, d, q, quem, agora))
            _cafe_mov('Reserva', 'Central', antes)      # devolve a reserva e registra o envio
            _cafe_mov('Central', d, q)
        else:
            # não marcado: fica reservado para este PDV, fora do saldo livre da Central
            db.execute('UPDATE oc_distrib SET qtd_reservada=? WHERE id=?', (q, did))
            alt = 'reserva alterada' if antes > TOL else None
            _fluxo(db, agora, quem, d, ped['id'], iid, it['nome'], it['unidade'], q - antes, _origem(dist), 'reservado', None, alt)
            _fluxo(db, agora, quem, d, ped['id'], iid, it['nome'], it['unidade'], antes - q, 'reservado', 'central', None, alt)
            _cafe_mov('Reserva', 'Central', antes - q)
            if q > TOL:
                falta += 1
                reservados.append(f'{it["nome"]}: {q:g} para {d}')
        saida += q
    obs = obs or it['obs_baixa']
    for d, q in (('Avaria', avaria - (it['qtd_avaria'] or 0)), ('Consumo interno', consumo - (it['qtd_consumo'] or 0))):
        if abs(q) > TOL:
            db.execute("""INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs)
                          VALUES (?,?,?,?,?,?,?,?)""", (ped['id'], iid, rodada, d, q, quem, agora, obs))
            _cafe_mov('Avaria/consumo', 'Central', -q)
    if ped['tipo'] == 'revenda' and it['ref_id'] and abs(saida - it['saida']) > TOL:
        db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)-? WHERE id=?',
                   (saida - it['saida'], it['ref_id']))
    db.execute('UPDATE oc_itens SET qtd_avaria=?, qtd_consumo=?, obs_baixa=? WHERE id=?',
               (avaria or None, consumo or None, obs, iid))
    if not falta:
        db.execute('UPDATE oc_itens SET sep_em=?, sep_por=? WHERE id=?', (agora, quem, iid))
    return reservados


def _grupos_conjunta(notas, pdvs):
    """Junta os produtos iguais de várias notas. notas = [(ped, itens)]."""
    grupos = {}
    for ped, itens in notas:
        for it in itens:
            _planejar(it, pdvs)
            it['ped'] = ped
            grupos.setdefault(it['ref_id'] or (it['nome'] or '').strip().upper(), []).append(it)
    out = []
    for its in grupos.values():
        abertos = [i for i in its if not i['sep_em']]
        feitos = [i for i in its if i['sep_em']]
        ja = lambda i, d: i['sep_em'] or (i['dist'].get(d) or {}).get('sep_em')
        ult = max(feitos, key=lambda i: i['sep_em']) if feitos else its[0]
        g = {'id': its[0]['id'], 'nome': its[0]['nome'], 'unidade': its[0]['unidade'], 'its': its, 'abertos': abertos,
             'qtd_recebida': sum(i['qtd_recebida'] or 0 for i in its),
             'a_dividir': sum(i['a_dividir'] for i in abertos if i['a_dividir'] > TOL),
             'iniciado': any(i['iniciado'] for i in its),
             'sep_em': None if abertos else ult['sep_em'], 'sep_por': ult['sep_por'],
             'obs_baixa': next((i['obs_baixa'] for i in its if i['obs_baixa']), None),
             'plan': {}, 'sug': {}, 'dist': {}, 'ja': {},
             'partes': [(i['ped']['id'], i['ped']['nf_numero'], i['qtd_recebida'] or 0) for i in its]}
        so = abertos or its
        g['qtd_avaria'] = sum(i['qtd_avaria'] or 0 for i in so)
        g['qtd_consumo'] = sum(i['qtd_consumo'] or 0 for i in so)
        fora = (sum((i['qtd_avaria'] or 0) + (i['qtd_consumo'] or 0) + (i['qtd_ajuste'] or 0) for i in its)
                - g['qtd_avaria'] - g['qtd_consumo'])
        for d in pdvs:
            g['plan'][d] = sum(i['plan'][d] for i in its)
            enviado = sum(i['sug'][d] for i in its if ja(i, d))
            falta = sum(i['sug'][d] for i in abertos if not ja(i, d))
            livre = any(not ja(i, d) for i in abertos)
            if not livre or (enviado > TOL and falta <= TOL):      # este PDV já recebeu tudo
                datas = [i['dist'][d] for i in its if (i['dist'].get(d) or {}).get('sep_em')]
                x = max(datas, key=lambda r: r['sep_em']) if datas else {}
                g['sug'][d] = enviado
                g['dist'][d] = {'sep_em': x.get('sep_em') or ult['sep_em'] or '', 'sep_por': x.get('sep_por') or ult['sep_por']}
            else:
                g['sug'][d] = falta
                if enviado > TOL:
                    g['ja'][d] = enviado
                    fora += enviado
            g['dist'].setdefault(d, {})['qtd_reservada'] = sum((i['dist'].get(d) or {}).get('qtd_reservada') or 0 for i in abertos)
        g['base'] = g['qtd_recebida'] - fora       # de onde saem os campos da tela
        # se alguém mexer numa das notas com esta tela aberta, a assinatura muda e nada é gravado
        g['assin'] = '|'.join(f"{i['id']}:{i['qtd_recebida']}:{i['saida']}:{i['sep_em'] or ''}:"
                              + ','.join(d for d in pdvs if ja(i, d)) for i in its)
        out.append(g)
    return sorted(out, key=lambda g: (len(g['its']) < 2, (g['nome'] or '').upper()))


def _repartir(g, totais):
    """Divide os totais digitados (PDVs + Avaria + Consumo) entre as notas em aberto do produto, mexendo o
    mínimo no que já estava em cada nota e sem deixar uma nota negativa se a outra tem sobra."""
    its = g['abertos']
    base = lambda i, d: (i['qtd_avaria'] or 0) if d == 'Avaria' else (i['qtd_consumo'] or 0) if d == 'Consumo' else i['sug'][d]
    pode = {d: [i for i in its if d in ('Avaria', 'Consumo') or not (i['dist'].get(d) or {}).get('sep_em')] for d in totais}
    al = {i['id']: {d: base(i, d) for d in totais if i in pode[d]} for i in its}
    fixo = {i['id']: i['enviado'] for i in its}
    livre = lambda i: (i['qtd_recebida'] or 0) - fixo[i['id']] - (i['qtd_ajuste'] or 0) - sum(al[i['id']].values())
    for d, tot in totais.items():
        dif = tot - sum(al[i['id']][d] for i in pode[d])
        while dif < -TOL:                      # diminuiu: tira primeiro da nota mais apertada
            i = min((x for x in pode[d] if al[x['id']][d] > 0), key=livre)
            q = min(al[i['id']][d], -dif)
            al[i['id']][d] -= q; dif += q
        if dif > TOL:                          # aumentou: põe onde há sobra, o resto na primeira
            for i in sorted(pode[d], key=livre, reverse=True):
                q = min(dif, max(livre(i), 0))
                al[i['id']][d] += q; dif -= q
            if dif > TOL:
                al[pode[d][0]['id']][d] += dif
    for a in its:                              # nota que passou do que chegou: passa o excesso para a outra
        for d in totais:
            for b in its:
                if b is a or a not in pode[d] or b not in pode[d]:
                    continue
                q = min(-livre(a), livre(b), al[a['id']][d])
                if q > TOL:
                    al[a['id']][d] -= q; al[b['id']][d] += q
    return {k: {d: round(q, 4) for d, q in v.items()} for k, v in al.items()}


def _salvar_itens(db, pid, tipo, form):
    """Lê as linhas do formulário (item_ref[], item_nome[], ... e dest_<destino>[])."""
    db.execute('DELETE FROM oc_distrib WHERE item_id IN (SELECT id FROM oc_itens WHERE pedido_id=?)', (pid,))
    db.execute('DELETE FROM oc_itens WHERE pedido_id=?', (pid,))
    refs = form.getlist('item_ref')
    nomes = form.getlist('item_nome')
    unids = form.getlist('item_unid')
    precos = form.getlist('item_preco')
    novos = form.getlist('item_novo')
    cats = form.getlist('item_cat')
    fornecedor = (form.get('fornecedor') or '').strip() or None
    criados = []
    dests = DESTINOS[tipo]
    qtds = {d: form.getlist('dest_' + d) for d in dests}
    semdiv = form.getlist('item_semdiv')
    n = 0
    for i, nome in enumerate(nomes):
        nome = (nome or '').strip()
        if not nome:
            continue
        por_dest = {d: (_f(qtds[d][i]) if i < len(qtds[d]) else None) or 0 for d in dests}
        sd = (_f(semdiv[i]) if i < len(semdiv) else None) or 0
        total = sum(por_dest.values()) + sd
        if total <= 0:
            continue
        ref = refs[i].strip() if i < len(refs) else ''
        unid = ((unids[i] if i < len(unids) else '') or '').strip() or 'un'
        preco = _f(precos[i]) if i < len(precos) else None
        if not ref.isdigit() and i < len(novos) and novos[i] == '1' and tipo != 'cafe':
            cat = ((cats[i] if i < len(cats) else '') or '').strip() or 'Outros'
            if tipo == 'revenda':
                cur = db.execute('''INSERT INTO estoque_revenda (categoria, nome, unidade, estoque_atual, estoque_minimo,
                                    pdv, preco, fornecedor) VALUES (?,?,?,0,0,'Central',?,?)''',
                                 (cat, nome, unid, preco, fornecedor))
            else:
                cur = db.execute('''INSERT INTO insumos (nome, unidade_compra, preco_compra, unidade_uso, fator_conversao,
                                    fornecedor, categoria) VALUES (?,?,?,?,1,?,?)''',
                                 (nome, unid, preco or 0, unid, fornecedor, cat))
            ref = str(cur.lastrowid)
            criados.append(nome)
        cur = db.execute('''INSERT INTO oc_itens (pedido_id, ref_id, nome, unidade, qtd_pedida, preco_unit)
                            VALUES (?,?,?,?,?,?)''',
                         (pid, int(ref) if ref.isdigit() else None, nome, unid, total, preco))
        iid = cur.lastrowid
        for d, q in por_dest.items():
            if q > 0:
                db.execute('INSERT INTO oc_distrib (item_id, destino, qtd_pedida) VALUES (?,?,?)', (iid, d, q))
        n += 1
    if criados:
        flash('Produto(s) novo(s) cadastrado(s) com o fornecedor ' + (fornecedor or '—') + ': ' + ', '.join(criados)
              + '. Confira o cadastro depois.', 'info')
    return n


# Arquivos das notas fiscais ficam numa pasta ao lado do banco (no Volume, quando houver); nunca no git.
NF_EXT = {'.pdf', '.jpg', '.jpeg', '.png', '.webp', '.xml'}
NF_MAX = 10 * 1024 * 1024


def _nf_pasta(db, ped):
    base = os.path.dirname(os.path.abspath(db.execute('PRAGMA database_list').fetchone()[2]))
    # o carimbo de criação evita que um pedido novo herde arquivos de um excluído com o mesmo número
    carimbo = ''.join(c for c in str(ped['criado_em'] or '') if c.isdigit())
    return os.path.join(base, 'nf_arquivos', f'{ped["id"]}_{carimbo}')


def _nf_listar(db, ped):
    pasta = _nf_pasta(db, ped)
    return sorted(os.listdir(pasta)) if os.path.isdir(pasta) else []


def _nf_salvar(db, ped, arquivos):
    ok, erros = 0, []
    pasta = _nf_pasta(db, ped)
    for a in arquivos:
        if not a or not a.filename:
            continue
        nome, ext = os.path.splitext(secure_filename(a.filename))
        ext = ext.lower() or os.path.splitext(a.filename)[1].lower()
        dados = a.read(NF_MAX + 1)
        if ext not in NF_EXT:
            erros.append(f'{a.filename}: use PDF, foto (JPG/PNG) ou XML')
        elif len(dados) > NF_MAX:
            erros.append(f'{a.filename}: maior que 10 MB')
        else:
            os.makedirs(pasta, exist_ok=True)
            nome = nome[:80] or 'nota'
            destino, n = f'{nome}{ext}', 1
            while os.path.exists(os.path.join(pasta, destino)):
                n += 1
                destino = f'{nome}_{n}{ext}'
            with open(os.path.join(pasta, destino), 'wb') as saida:
                saida.write(dados)
            ok += 1
    return ok, erros


def register(app, get_db, cafe_insumos=None):
    CAFE_INS[:] = cafe_insumos or []

    @app.context_processor
    def _oc_ctx():
        try:
            db = get_db()
            init_tables(db)
            n = contar_divergencias(db)
            na = db.execute("SELECT COUNT(*) FROM oc_pedidos WHERE status='aberto'").fetchone()[0]
            ns = len(_saldo_livre(db))
            nenv = db.execute("SELECT COUNT(*) FROM oc_envios WHERE status IN ('espera','pendente')").fetchone()[0]
            # notas recebidas com planejado ainda não separado (aba "A separar") também contam no menu Separações
            nenv += db.execute('''SELECT COUNT(DISTINCT p.id) FROM oc_distrib d JOIN oc_itens i ON i.id=d.item_id
                                  JOIN oc_pedidos p ON p.id=i.pedido_id
                                  WHERE p.status='recebido' AND p.tipo IN ('revenda','cafe') AND d.destino!='Central'
                                  AND d.qtd_pedida>0.005 AND d.qtd_reservada IS NULL AND d.sep_em IS NULL
                                  AND i.sep_em IS NULL AND COALESCE(i.qtd_recebida,0)>0''').fetchone()[0]
            # PDVs com produto reservado (guardado na Central, ainda sem folha) também contam no menu Separações
            nenv += db.execute('''SELECT COUNT(DISTINCT d.destino) FROM oc_distrib d JOIN oc_itens i ON i.id=d.item_id
                                  JOIN oc_pedidos p ON p.id=i.pedido_id
                                  WHERE p.status='recebido' AND p.tipo IN ('revenda','cafe') AND d.destino!='Central'
                                  AND d.qtd_reservada>0.005 AND d.sep_em IS NULL AND i.sep_em IS NULL''').fetchone()[0]
            db.close()
        except Exception:
            n, na, ns, nenv = 0, 0, 0, 0
        return dict(n_oc_divergencias=n, n_oc_abertos=na, n_oc_sem_sep=ns, n_oc_envios=nenv)

    @app.route('/compras-pedidos')
    def oc_lista():
        db = get_db(); init_tables(db)
        tipo = request.args.get('tipo', '')
        status = request.args.get('status', '')
        sql = '''SELECT p.*, (SELECT COUNT(*) FROM oc_itens i WHERE i.pedido_id=p.id) AS n_itens,
                        (SELECT SUM(qtd_pedida*COALESCE(preco_unit,0)) FROM oc_itens i WHERE i.pedido_id=p.id) AS total
                 FROM oc_pedidos p WHERE 1=1'''
        args = []
        if tipo in TIPOS:
            sql += ' AND p.tipo=?'; args.append(tipo)
        if status in STATUS:
            sql += ' AND p.status=?'; args.append(status)
        forn = request.args.get('fornecedor', '')
        de, ate = request.args.get('de', ''), request.args.get('ate', '')
        if forn:
            sql += ' AND p.fornecedor=?'; args.append(forn)
        if de:
            sql += ' AND p.data_pedido>=?'; args.append(de)
        if ate:
            sql += ' AND p.data_pedido<=?'; args.append(ate)
        sql += " ORDER BY CASE p.status WHEN 'aberto' THEN 0 WHEN 'recebido' THEN 1 ELSE 2 END, p.data_pedido DESC, p.id DESC"
        peds = [dict(r) for r in db.execute(sql, args).fetchall()]
        ordem = request.args.get('ordem', '')
        direc = 'asc' if request.args.get('dir') == 'asc' else 'desc'
        _col = {'id': 'id', 'tipo': 'tipo', 'fornecedor': 'fornecedor', 'data': 'data_pedido',
                'itens': 'n_itens', 'total': 'total', 'chegada': 'data_prevista', 'status': 'status'}
        if ordem in _col:
            c = _col[ordem]
            def _k(p):
                v = p.get(c)
                if c == 'status':
                    return list(STATUS).index(v) if v in STATUS else 99
                if isinstance(v, str):
                    v = v.lower()
                return v
            com = [p for p in peds if _k(p) not in (None, '')]
            sem = [p for p in peds if _k(p) in (None, '')]
            com.sort(key=lambda p: (_k(p), p['id']), reverse=(direc == 'desc'))
            peds = com + sem   # vazios sempre no fim
        else:
            ordem = ''
        for p in peds:
            its = db.execute('SELECT * FROM oc_itens WHERE pedido_id=?', (p['id'],)).fetchall()
            p['n_div'] = sum(1 for it in its if _divergente(it) and not it['revisado'])
            p['n_sep'] = sum(1 for it in its if it['sep_em'])
            p['reservas'] = [r[0] for r in db.execute('''SELECT DISTINCT d.destino FROM oc_distrib d
                JOIN oc_itens i ON i.id=d.item_id WHERE i.pedido_id=? AND d.qtd_reservada>0''', (p['id'],)).fetchall()]
            p['iniciado'] = p['n_sep'] > 0 or db.execute('''SELECT 1 FROM oc_distrib d JOIN oc_itens i ON i.id=d.item_id
                WHERE i.pedido_id=? AND (d.sep_em IS NOT NULL OR d.qtd_reservada IS NOT NULL) LIMIT 1''', (p['id'],)).fetchone() is not None
        ndiv = contar_divergencias(db)
        sem_sep = _linhas_por_categoria(db, _saldo_livre(db))
        sem_nota = _sem_nota(db)
        na_central = _na_central_por_pedido(db)
        fornecedores = [r[0] for r in db.execute(
            'SELECT DISTINCT fornecedor FROM oc_pedidos ORDER BY fornecedor COLLATE NOCASE').fetchall()]
        por_pdv = {d: {k: len(v) for k, v in x.items()} for d, x in _por_pdv(db).items()}
        db.close()
        return render_template('oc_lista.html', pedidos=peds, TIPOS=TIPOS, STATUS=STATUS,
                               tipo=tipo, status=status, ndiv=ndiv, sem_sep=sem_sep, sem_nota=sem_nota, fornecedores=fornecedores,
                               na_central=na_central, por_pdv=por_pdv,
                               fornecedor=forn, de=de, ate=ate, ordem=ordem, direc=direc,
                               hoje=datetime.now().strftime('%Y-%m-%d'))

    @app.route('/estoque-revenda/<int:rid>/fornecedores', methods=['GET', 'POST'])
    def revenda_fornecedores(rid):
        """Outros fornecedores de um produto de revenda (janela no Estoque Central)."""
        db = get_db(); init_tables(db)
        erro = None
        if request.method == 'POST':
            f = request.form
            acao = f.get('acao')
            forn = (f.get('fornecedor') or '').strip()
            prod = db.execute('SELECT preco, fornecedor FROM estoque_revenda WHERE id=?', (rid,)).fetchone()
            existe = db.execute("""SELECT fornecedor FROM oc_forn_extra WHERE tipo='revenda' AND ref_id=?
                                   AND UPPER(TRIM(fornecedor))=UPPER(?)""", (rid, forn)).fetchone()
            agora = _agora()
            if not prod or not forn:
                erro = 'Informe o fornecedor.'
            elif acao == 'salvar':
                preco = _f(f.get('preco'))
                if preco is not None and preco <= 0:
                    preco = None
                if (prod['fornecedor'] or '').strip().upper() == forn.upper():
                    erro = 'Este já é o fornecedor principal: mude o preço dele na linha do produto.'
                elif existe:
                    db.execute("UPDATE oc_forn_extra SET preco=?, em=? WHERE tipo='revenda' AND ref_id=? AND fornecedor=?",
                               (preco, agora, rid, existe[0]))
                else:
                    nomes = {n.upper(): n for n in _forn_oc(db)}
                    for r in db.execute("SELECT DISTINCT fornecedor FROM estoque_revenda WHERE COALESCE(fornecedor,'')!=''"):
                        nomes.setdefault(r[0].strip().upper(), r[0].strip())
                    forn = nomes.get(forn.upper(), forn)   # mesmo nome já usado nos pedidos
                    db.execute("INSERT INTO oc_forn_extra (tipo, ref_id, fornecedor, preco, em) VALUES ('revenda',?,?,?,?)",
                               (rid, forn, preco, agora))
            elif acao == 'remover':
                db.execute("DELETE FROM oc_forn_extra WHERE tipo='revenda' AND ref_id=? AND UPPER(TRIM(fornecedor))=UPPER(?)",
                           (rid, forn))
            elif acao == 'principal':
                info = fornecedores_revenda(db, rid)
                l = next((x for x in info['fornecedores'] if x['fornecedor'].upper() == forn.upper()), None)
                if not l or l['principal']:
                    erro = 'Fornecedor não encontrado.'
                else:
                    p0 = next((x for x in info['fornecedores'] if x['principal']), None)
                    antigo = p0.get('vale') if p0 and p0.get('vale') is not None else prod['preco']
                    if prod['fornecedor']:
                        # o principal de antes vira "outro fornecedor", com o preço que tinha
                        db.execute("DELETE FROM oc_forn_extra WHERE tipo='revenda' AND ref_id=? AND UPPER(TRIM(fornecedor))=UPPER(?)",
                                   (rid, prod['fornecedor'].strip()))
                        db.execute("""INSERT OR REPLACE INTO oc_forn_extra (tipo, ref_id, fornecedor, preco, em)
                                      VALUES ('revenda',?,?,?,?)""", (rid, prod['fornecedor'].strip(), antigo, agora))
                    db.execute("DELETE FROM oc_forn_extra WHERE tipo='revenda' AND ref_id=? AND UPPER(TRIM(fornecedor))=UPPER(?)",
                               (rid, l['fornecedor']))
                    novo = l.get('vale') if l.get('vale') is not None else (l['preco'] if l['preco'] is not None else l['pago'])
                    if novo is None:
                        novo = prod['preco']
                    db.execute('UPDATE estoque_revenda SET fornecedor=? WHERE id=?', (l['fornecedor'], rid))
                    if novo is not None:
                        if prod['preco'] is None or abs(novo - prod['preco']) >= 0.005:
                            db.execute("""INSERT INTO historico_precos_revenda (produto_id, preco_anterior, preco_novo, fornecedor)
                                          VALUES (?,?,?,?)""", (rid, prod['preco'], novo, l['fornecedor']))
                            db.execute('UPDATE estoque_revenda SET preco=? WHERE nome=(SELECT nome FROM estoque_revenda WHERE id=?)',
                                       (novo, rid))
                        # marca de quem é o preço do cadastro agora
                        db.execute("""INSERT INTO oc_precos (tipo, ref_id, nome, unidade, preco_anterior, preco_novo, fornecedor,
                                      pedido_id, origem, em) VALUES ('revenda',?,?,?,?,?,?,NULL,'fornecedor principal',?)""",
                                   (rid, info['nome'], info['unidade'], prod['preco'], novo, l['fornecedor'], agora))
            if not erro:
                db.commit()
        info = fornecedores_revenda(db, rid)
        db.close()
        if not info:
            return jsonify(erro='Produto não encontrado.'), 404
        info['erro'] = erro
        return jsonify(info)

    @app.route('/compras-pedidos/novo/<tipo>', methods=['GET', 'POST'])
    def oc_novo(tipo):
        if tipo not in TIPOS:
            return redirect(url_for('oc_lista'))
        db = get_db(); init_tables(db)
        if request.method == 'POST':
            f = request.form
            cur = db.execute('''INSERT INTO oc_pedidos (tipo, fornecedor, data_pedido, data_prevista, obs)
                                VALUES (?,?,?,?,?)''',
                             (tipo, f.get('fornecedor', '').strip(), f.get('data_pedido') or None,
                              f.get('data_prevista') or None, f.get('obs', '').strip()))
            pid = cur.lastrowid
            n = _salvar_itens(db, pid, tipo, f)
            if n == 0:
                db.rollback(); db.close()
                flash('Inclua pelo menos um produto com quantidade.', 'danger')
                return redirect(url_for('oc_novo', tipo=tipo))
            _precos_do_pedido(db, pid, 'pedido')
            db.commit(); db.close()
            flash(f'Pedido #{pid} lançado com {n} produto(s).', 'success')
            return redirect(url_for('oc_ver', pid=pid))
        prods = _produtos(db, tipo)
        fo = _forn_oc(db)
        cats = _categorias(db, tipo)
        db.close()
        return render_template('oc_form.html', tipo=tipo, fornecedores_oc=fo, categorias=cats, TIPOS=TIPOS, destinos=_dest_form(tipo),
                               produtos=prods, ped=None, itens=[],
                               hoje=datetime.now().strftime('%Y-%m-%d'))

    @app.route('/compras-pedidos/<int:pid>/editar', methods=['GET', 'POST'])
    def oc_editar(pid):
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped:
            db.close(); return redirect(url_for('oc_lista'))
        if ped['status'] != 'aberto':
            db.close()
            flash('Pedido já recebido não pode ser editado.', 'warning')
            return redirect(url_for('oc_ver', pid=pid))
        if request.method == 'POST':
            f = request.form
            db.execute('UPDATE oc_pedidos SET fornecedor=?, data_pedido=?, data_prevista=?, obs=? WHERE id=?',
                       (f.get('fornecedor', '').strip(), f.get('data_pedido') or None,
                        f.get('data_prevista') or None, f.get('obs', '').strip(), pid))
            n = _salvar_itens(db, pid, ped['tipo'], f)
            _precos_do_pedido(db, pid, 'pedido editado')
            db.commit(); db.close()
            flash(f'Pedido #{pid} atualizado ({n} produto(s)).', 'success')
            return redirect(url_for('oc_ver', pid=pid))
        prods = _produtos(db, ped['tipo'])
        fo = _forn_oc(db)
        cats = _categorias(db, ped['tipo'])
        db.close()
        return render_template('oc_form.html', tipo=ped['tipo'], fornecedores_oc=fo, categorias=cats, TIPOS=TIPOS,
                               destinos=_dest_form(ped['tipo']), produtos=prods, ped=ped, itens=itens,
                               hoje=datetime.now().strftime('%Y-%m-%d'))

    @app.route('/compras-pedidos/precos')
    def oc_precos():
        db = get_db(); init_tables(db)
        rows = db.execute('SELECT * FROM oc_precos ORDER BY em DESC, id DESC').fetchall()
        db.close()
        return render_template('oc_precos.html', rows=rows, TIPOS=TIPOS)

    @app.route('/compras-pedidos/<int:pid>')
    def oc_ver(pid):
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        hist = [dict(r) for r in db.execute('SELECT * FROM oc_historico WHERE pedido_id=? ORDER BY id', (pid,)).fetchall()]
        mud = {r['ref_id']: dict(r) for r in db.execute(
            'SELECT * FROM oc_precos WHERE pedido_id=? AND preco_anterior IS NOT NULL ORDER BY id', (pid,)).fetchall()}
        for it in itens:
            it['mud'] = mud.get(it['ref_id'])
        packs = _packs(db, ped['tipo']) if ped else {}
        for it in itens:
            it['pack'] = packs.get(it['ref_id'])
        arquivos = _nf_listar(db, ped) if ped else []
        db.close()
        if not ped:
            return redirect(url_for('oc_lista'))
        usados = [d for d in DESTINOS[ped['tipo']] if d != 'Compra' and any(d in it['dist'] for it in itens)]
        tem_div = any(it['a_dividir'] > TOL for it in itens)
        n_sep = sum(1 for it in itens if it['iniciado'])
        na_central = _txt_central([(it['saldo'], it['unidade']) for it in itens]) if ped['status'] == 'separado' else ''
        return render_template('oc_ver.html', ped=ped, itens=itens, TIPOS=TIPOS, STATUS=STATUS,
                               destinos=usados, tem_div=tem_div, n_sep=n_sep, hist=hist, arquivos=arquivos,
                               na_central=na_central, acrescimos=_acrescimos(ped))

    @app.route('/compras-pedidos/<int:pid>/excluir', methods=['POST'])
    def oc_excluir(pid):
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped:
            db.close(); return redirect(url_for('oc_lista'))
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        quem = request.form.get('excluido_por', '').strip()
        motivo = request.form.get('motivo', '').strip()
        if not quem:
            db.close()
            flash('Informe quem está excluindo o pedido.', 'danger')
            return redirect(request.referrer or url_for('oc_lista'))
        if ped['status'] == 'ajustado':
            db.close()
            flash('Este pedido foi fechado no ajuste de inventário e não pode ser excluído (desfaria a entrada no estoque recontado).', 'danger')
            return redirect(request.referrer or url_for('oc_lista'))
        desfeito = False
        if ped['status'] != 'aberto':
            desfeito = True
            if ped['tipo'] == 'insumos':
                logs = db.execute("""SELECT insumo_id, SUM(estoque_cozinha_depois-estoque_cozinha_antes) AS dc,
                                            SUM(estoque_central_depois-estoque_central_antes) AS dn
                                     FROM insumo_ajuste_log WHERE obs LIKE ? GROUP BY insumo_id""",
                                  (f'Pedido de compra #{pid} (%',)).fetchall()
                for lg in logs:
                    ins = db.execute('SELECT estoque_atual, estoque_central FROM insumos WHERE id=?',
                                     (lg['insumo_id'],)).fetchone()
                    if not ins:
                        continue
                    c0, n0 = ins['estoque_atual'] or 0, ins['estoque_central'] or 0
                    c1, n1 = round(c0 - (lg['dc'] or 0), 4), round(n0 - (lg['dn'] or 0), 4)
                    db.execute('UPDATE insumos SET estoque_atual=?, estoque_central=? WHERE id=?',
                               (c1, n1, lg['insumo_id']))
                    db.execute("""INSERT INTO insumo_ajuste_log (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
                                  estoque_cozinha_depois, estoque_central_depois, obs) VALUES (?,?,?,?,?,?,?)""",
                               (lg['insumo_id'], agora[:10], c0, n0, c1, n1, f'Exclusão do pedido de compra #{pid}'))
            elif ped['tipo'] == 'cafe':
                db.execute('DELETE FROM cafe_estoque_entradas WHERE obs IN (?,?)',
                           (_obs_cafe(pid), _obs_cafe(pid, True)))
            else:
                for it in itens:
                    if not it['ref_id']:
                        continue
                    liquido = it['saldo']   # recebido − enviado − reservado − avaria − consumo
                    if abs(liquido) > TOL:
                        db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)-? WHERE id=?',
                                   (liquido, it['ref_id']))
        snap = [{'nome': it['nome'], 'unidade': it['unidade'], 'qtd_pedida': it['qtd_pedida'],
                 'preco_unit': it['preco_unit'], 'qtd_recebida': it['qtd_recebida'], 'preco_nf': it['preco_nf'],
                 'dist': {k: {'pedida': v['qtd_pedida'], 'separada': v['qtd_separada'], 'reservada': v['qtd_reservada']} for k, v in it['dist'].items()},
                 'a_dividir': it['a_dividir'], 'avaria': it['qtd_avaria'], 'consumo': it['qtd_consumo'], 'ajuste': it['qtd_ajuste'],
                 'separado_em': it['sep_em'], 'separado_por': it['sep_por']} for it in itens]
        db.execute('''INSERT INTO oc_exclusoes (pedido_id, tipo, fornecedor, data_pedido, data_prevista, status, total,
                      n_itens, itens_json, nf_numero, recebido_por, separado_por, estoque_desfeito, excluido_por,
                      motivo, excluido_em) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (pid, ped['tipo'], ped['fornecedor'], ped['data_pedido'], ped['data_prevista'], ped['status'],
                    sum(it['total_pedido'] for it in itens), len(itens), json.dumps(snap, ensure_ascii=False),
                    ped['nf_numero'], ped['recebido_por'], ped['separado_por'], 1 if desfeito else 0,
                    quem, motivo or None, agora))
        for it in itens:
            for d, v in it['dist'].items():
                if not v['sep_em'] and not it['sep_em']:
                    _fluxo(db, agora, quem, d, pid, it['id'], it['nome'], it['unidade'], v['qtd_reservada'], 'reservado',
                           'excluida', None, motivo or None)
        # se o preço atual do produto veio deste pedido, volta ao que era antes dele
        for ref in [r[0] for r in db.execute('SELECT DISTINCT ref_id FROM oc_precos WHERE pedido_id=?', (pid,)).fetchall()]:
            ult = db.execute('SELECT * FROM oc_precos WHERE tipo=? AND ref_id=? ORDER BY id DESC LIMIT 1',
                             (ped['tipo'], ref)).fetchone()
            if not ult or ult['pedido_id'] != pid:
                continue
            antes = db.execute('SELECT preco_anterior FROM oc_precos WHERE tipo=? AND ref_id=? AND pedido_id=? ORDER BY id LIMIT 1',
                               (ped['tipo'], ref, pid)).fetchone()[0]
            if antes:
                _registrar_preco(db, ped['tipo'], ref, ult['nome'], ult['unidade'], antes, ult['fornecedor'],
                                 pid, 'pedido excluído')
        db.execute('DELETE FROM oc_distrib WHERE item_id IN (SELECT id FROM oc_itens WHERE pedido_id=?)', (pid,))
        db.execute('DELETE FROM oc_itens WHERE pedido_id=?', (pid,))
        db.execute('DELETE FROM oc_pedidos WHERE id=?', (pid,))
        db.commit(); db.close()
        flash(f'Pedido #{pid} excluído e guardado no histórico de exclusões.' + (' A entrada no estoque foi desfeita.' if desfeito else ''), 'success')
        return redirect(url_for('oc_lista'))

    @app.route('/compras-pedidos/<int:pid>/nf/arquivo', methods=['POST'])
    def oc_nf_enviar(pid):
        db = get_db(); init_tables(db)
        ped, _ = _carregar(db, pid)
        if not ped:
            db.close()
            return redirect(url_for('oc_lista'))
        ok, erros = _nf_salvar(db, ped, request.files.getlist('arquivo'))
        db.close()
        if ok:
            flash(f'{ok} arquivo(s) da nota anexado(s).', 'success')
        for e in erros:
            flash(e, 'danger')
        if not ok and not erros:
            flash('Escolha o arquivo da nota antes de enviar.', 'warning')
        return redirect(url_for('oc_ver', pid=pid))

    @app.route('/compras-pedidos/<int:pid>/nf/arquivo/<nome>', methods=['GET', 'POST'])
    def oc_nf_arquivo(pid, nome):
        db = get_db(); init_tables(db)
        ped, _ = _carregar(db, pid)
        pasta = _nf_pasta(db, ped) if ped else None
        achou = ped and nome in _nf_listar(db, ped)
        db.close()
        if not achou:
            abort(404)
        if request.method == 'POST':    # remover
            os.remove(os.path.join(pasta, nome))
            flash(f'Arquivo {nome} removido.', 'success')
            return redirect(url_for('oc_ver', pid=pid))
        return send_from_directory(pasta, nome, as_attachment=nome.lower().endswith('.xml'))

    @app.route('/compras-pedidos/<int:pid>/nf', methods=['POST'])
    def oc_salvar_nf(pid):
        db = get_db(); init_tables(db)
        nf = request.form.get('nf_numero', '').strip() or None
        db.execute('UPDATE oc_pedidos SET nf_numero=? WHERE id=?', (nf, pid))
        db.commit(); db.close()
        flash(f'Nº da nota fiscal salvo: {nf}.' if nf else 'Nº da nota fiscal apagado.', 'success')
        return redirect(url_for('oc_ver', pid=pid))

    @app.route('/compras-pedidos/<int:pid>/desconto', methods=['POST'])
    def oc_salvar_desconto(pid):
        """Desconto e acréscimos lançados (ou corrigidos) depois da conferência: refaz o preço final de cada produto."""
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        volta = redirect(url_for('oc_ver', pid=pid))
        if not ped or ped['status'] == 'aberto':
            db.close(); return volta
        desconto = max(_f(request.form.get('desconto_nf')) or 0, 0)
        acresc = _acrescimos_form(request.form)
        mais = sum(a['valor'] for a in acresc)
        brutos = [(it['qtd_recebida'] or 0, it['preco_unit'],
                   it['preco_bruto'] if it['preco_bruto'] is not None else it['preco_nf']) for it in itens]
        if desconto and desconto >= sum(q * (b or 0) for q, _, b in brutos):
            db.close()
            flash('O desconto não pode ser maior que o total da nota.', 'danger')
            return volta
        for it, (_, _, bruto), p in zip(itens, brutos, _precos_finais(brutos, desconto, mais)):
            db.execute('UPDATE oc_itens SET preco_nf=?, preco_bruto=? WHERE id=?', (p, bruto, it['id']))
            # só corrige o cadastro se o preço de lá ainda for o desta nota (não mexe se já houve compra mais nova)
            atual = _preco_cadastro(db, ped['tipo'], it['ref_id'])[0] if it['ref_id'] else None
            if atual is not None and it['preco_nf'] is not None and abs(atual - it['preco_nf']) < TOL:
                _registrar_preco(db, ped['tipo'], it['ref_id'], it['nome'], it['unidade'], p, ped['fornecedor'], pid,
                                 'desconto/acréscimo na nota')
        db.execute('UPDATE oc_pedidos SET desconto_nf=?, acrescimos_nf=? WHERE id=?',
                   (desconto or None, json.dumps(acresc, ensure_ascii=False) if acresc else None, pid))
        db.commit()
        n = sum(1 for it in _carregar(db, pid)[1] if it['div_preco'])
        db.close()
        flash('Desconto e acréscimos da nota salvos. '
              + (f'{n} produto(s) ainda com preço diferente do pedido.' if n else 'Os preços batem com o pedido.'),
              'warning' if n else 'success')
        return volta

    @app.route('/compras-pedidos/<int:pid>/desfazer-recebimento', methods=['POST'])
    def oc_desfazer_recebimento(pid):
        """Quem conferiu se enganou: tira a entrada do estoque e o pedido volta a 'Aguardando entrega'."""
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped:
            db.close(); return redirect(url_for('oc_lista'))
        quem = request.form.get('por', '').strip()
        motivo = request.form.get('motivo', '').strip()
        if ped['status'] != 'recebido':
            db.close()
            flash('Só dá para desfazer o recebimento de um pedido recebido e ainda não baixado.', 'warning')
            return redirect(url_for('oc_ver', pid=pid))
        if any(it['iniciado'] or it['qtd_avaria'] or it['qtd_consumo'] or it['qtd_ajuste'] for it in itens):
            db.close()
            flash('Já há produtos separados, reservados ou baixados (avaria/consumo interno) nesta nota; não dá para desfazer o recebimento.', 'danger')
            return redirect(url_for('oc_ver', pid=pid))
        if not quem:
            db.close()
            flash('Informe quem está desfazendo o recebimento.', 'danger')
            return redirect(url_for('oc_ver', pid=pid))
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        if ped['tipo'] == 'insumos':
            logs = db.execute("""SELECT insumo_id, SUM(estoque_cozinha_depois-estoque_cozinha_antes) AS dc,
                                        SUM(estoque_central_depois-estoque_central_antes) AS dn
                                 FROM insumo_ajuste_log WHERE obs LIKE ? GROUP BY insumo_id""",
                              (f'Pedido de compra #{pid} (%',)).fetchall()
            for lg in logs:
                ins = db.execute('SELECT estoque_atual, estoque_central FROM insumos WHERE id=?',
                                 (lg['insumo_id'],)).fetchone()
                if not ins or (abs(lg['dc'] or 0) < TOL and abs(lg['dn'] or 0) < TOL):
                    continue
                c0, n0 = ins['estoque_atual'] or 0, ins['estoque_central'] or 0
                c1, n1 = round(c0 - (lg['dc'] or 0), 4), round(n0 - (lg['dn'] or 0), 4)
                db.execute('UPDATE insumos SET estoque_atual=?, estoque_central=? WHERE id=?', (c1, n1, lg['insumo_id']))
                # mesmo prefixo do log da entrada: a soma dos logs do pedido volta a zero
                db.execute("""INSERT INTO insumo_ajuste_log (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
                              estoque_cozinha_depois, estoque_central_depois, obs) VALUES (?,?,?,?,?,?,?)""",
                           (lg['insumo_id'], agora[:10], c0, n0, c1, n1, f'Pedido de compra #{pid} (recebimento desfeito)'))
        elif ped['tipo'] == 'cafe':
            db.execute('DELETE FROM cafe_estoque_entradas WHERE obs=?', (_obs_cafe(pid),))
        else:
            for it in itens:
                if it['ref_id'] and (it['qtd_recebida'] or 0) > TOL:
                    db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)-? WHERE id=?',
                               (it['qtd_recebida'], it['ref_id']))
        detalhe = json.dumps({'recebido_por': ped['recebido_por'], 'recebido_em': ped['recebido_em'], 'nf': ped['nf_numero'],
                              'itens': [{'nome': it['nome'], 'recebida': it['qtd_recebida'], 'preco_nf': it['preco_nf']}
                                        for it in itens]}, ensure_ascii=False)
        db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                   (pid, 'Recebimento desfeito', quem, motivo or None, detalhe, agora))
        db.execute('''UPDATE oc_itens SET qtd_recebida=NULL, preco_nf=NULL, preco_bruto=NULL, obs_conf=NULL, destino_entrada=NULL,
                      revisado=0, revisado_em=NULL, obs_revisao=NULL WHERE pedido_id=?''', (pid,))
        db.execute('UPDATE oc_distrib SET qtd_separada=NULL WHERE item_id IN (SELECT id FROM oc_itens WHERE pedido_id=?)', (pid,))
        db.execute('''UPDATE oc_pedidos SET status='aberto', recebido_por=NULL, recebido_em=NULL,
                      obs_recebimento=NULL, desconto_nf=NULL, acrescimos_nf=NULL WHERE id=?''', (pid,))
        db.commit(); db.close()
        flash(f'Recebimento do pedido #{pid} desfeito: a entrada saiu do estoque e o pedido voltou para "Aguardando entrega".', 'success')
        return redirect(url_for('oc_ver', pid=pid))

    @app.route('/compras-pedidos/referencia', methods=['GET', 'POST'])
    def oc_referencia():
        """Planograma (PDV abastecido) e venda estimada da semana por PDV x produto, vindos dos
        orçamentos da reestruturação (script exportar_referencia_pedidos.py). POST JSON substitui tudo."""
        db = get_db(); init_tables(db)
        if request.method == 'POST':
            d = request.get_json(force=True) or {}
            itens = d.get('itens') or []
            db.execute('DELETE FROM oc_referencia')
            for it in itens:
                db.execute('INSERT OR REPLACE INTO oc_referencia (pdv, produto, planograma, semana) VALUES (?,?,?,?)',
                           (it['pdv'], it['produto'], it.get('planograma'), it.get('semana')))
            db.execute('INSERT OR REPLACE INTO oc_referencia_info (id, fonte, atualizado_em) VALUES (1,?,?)',
                       (d.get('fonte'), datetime.now().strftime('%Y-%m-%d %H:%M')))
            db.commit(); db.close()
            return jsonify(ok=True, n=len(itens))
        info = db.execute('SELECT * FROM oc_referencia_info WHERE id=1').fetchone()
        n = db.execute('SELECT pdv, COUNT(*) FROM oc_referencia GROUP BY pdv').fetchall()
        db.close()
        return jsonify(info=dict(info) if info else None, por_pdv={r[0]: r[1] for r in n})

    @app.route('/compras-pedidos/exclusoes')
    def oc_exclusoes():
        db = get_db(); init_tables(db)
        rows = [dict(r) for r in db.execute('SELECT * FROM oc_exclusoes ORDER BY id DESC').fetchall()]
        db.close()
        for r in rows:
            r['itens'] = json.loads(r['itens_json'] or '[]')
        return render_template('oc_exclusoes.html', exclusoes=rows, TIPOS=TIPOS, STATUS=STATUS)

    # ── Conferência / entrada (pessoal do estoque) ─────────────────────────
    @app.route('/compras-pedidos/<int:pid>/conferir', methods=['GET', 'POST'])
    def oc_conferir(pid):
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped:
            db.close(); return redirect(url_for('oc_lista'))
        if ped['status'] != 'aberto':
            db.close()
            flash('Este pedido já foi conferido.', 'info')
            return redirect(url_for('oc_ver', pid=pid))
        if request.method == 'POST':
            f = request.form
            quem = f.get('recebido_por', '').strip()
            if not quem:
                db.close()
                flash('Informe quem está conferindo.', 'danger')
                return redirect(url_for('oc_conferir', pid=pid))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            destinos_ent = {}
            if ped['tipo'] == 'insumos':
                faltam = []
                for it in itens:
                    q = _f(f.get(f'rec_{it["id"]}')) or 0
                    d = f.get(f'ent_{it["id"]}', '')
                    if q > 0 and d not in ('Cozinha', 'Central', 'Dividir'):
                        faltam.append(it['nome']); continue
                    if d == 'Dividir':
                        qc = _f(f.get(f'entcoz_{it["id"]}')) or 0
                        qn = _f(f.get(f'entcen_{it["id"]}')) or 0
                        if abs(qc + qn - q) > TOL:
                            faltam.append(it['nome'] + ' (a soma Cozinha + Central não bate com o que chegou)'); continue
                    elif d == 'Cozinha':
                        qc, qn = q, 0
                    else:
                        qc, qn = 0, q
                    destinos_ent[it['id']] = (qc, qn)
                if faltam:
                    db.close()
                    flash('Escolha para onde vai a entrada de: ' + '; '.join(faltam), 'danger')
                    return redirect(url_for('oc_conferir', pid=pid))
            parcial = f.get('modo') == 'parcial'
            if parcial:
                chegou = {it['id']: _f(f.get(f'rec_{it["id"]}')) or 0 for it in itens}
                if not any(v > TOL for v in chegou.values()):
                    db.close()
                    flash('Nada foi marcado como chegado: informe o que veio nesta nota.', 'danger')
                    return redirect(url_for('oc_conferir', pid=pid))
            desconto = max(_f(f.get('desconto_nf')) or 0, 0)
            acresc = _acrescimos_form(f)
            brutos = []
            for it in itens:
                p = _f(f.get(f'preco_{it["id"]}'))
                brutos.append((_f(f.get(f'rec_{it["id"]}')) or 0, it['preco_unit'], p if p is not None else it['preco_unit']))
            if desconto and desconto >= sum(q * (b or 0) for q, _, b in brutos):
                db.close()
                flash('O desconto não pode ser maior que o total da nota.', 'danger')
                return redirect(url_for('oc_conferir', pid=pid))
            finais = _precos_finais(brutos, desconto, sum(a['valor'] for a in acresc))
            for it, (q, _, bruto), p in zip(itens, brutos, finais):
                if parcial and chegou[it['id']] <= TOL:
                    continue    # fica inteiro para a próxima nota
                dest_txt = None
                if it['id'] in destinos_ent:
                    qc, qn = destinos_ent[it['id']]
                    dest_txt = ('Cozinha' if qn <= TOL else 'Central' if qc <= TOL
                                else f'Cozinha {qc:g} / Central {qn:g}'.replace('.', ','))
                db.execute('UPDATE oc_itens SET qtd_recebida=?, preco_nf=?, preco_bruto=?, obs_conf=?, destino_entrada=? WHERE id=?',
                           (q, p, bruto,
                            f.get(f'obs_{it["id"]}', '').strip() or None, dest_txt, it['id']))
                _entrada_estoque(db, ped, it, q, agora, destinos_ent.get(it['id']))
            if ped['tipo'] == 'revenda':
                _salvar_packs(db, itens, f)
            _precos_do_pedido(db, pid, 'nota fiscal', 'preco_nf')
            _, erros_nf = _nf_salvar(db, ped, request.files.getlist('arquivo'))
            for e in erros_nf:
                flash(e + ' (anexe de novo na tela do pedido)', 'warning')
            novo = _separar_restante(db, ped, itens, chegou, quem, agora) if parcial else None
            if novo:
                flash(f'O que não veio ficou no pedido #{novo}, aguardando a outra nota.', 'info')
            db.execute('''UPDATE oc_pedidos SET status='recebido', recebido_por=?, recebido_em=?,
                          nf_numero=?, obs_recebimento=?, desconto_nf=?, acrescimos_nf=? WHERE id=?''',
                       (quem, agora, f.get('nf_numero', '').strip() or None,
                        f.get('obs_recebimento', '').strip() or None, desconto or None,
                        json.dumps(acresc, ensure_ascii=False) if acresc else None, pid))
            db.commit()
            _, novos = _carregar(db, pid)
            db.close()
            ndiv = sum(1 for it in novos if it['div_qtd'] or it['div_preco'])
            if ndiv:
                flash(f'Entrada registrada. {ndiv} item(ns) com divergência foram enviados para revisão do comprador.', 'warning')
            else:
                flash('Entrada registrada. Tudo conferido sem divergência.', 'success')
            if ped['tipo'] != 'insumos':
                return redirect(url_for('oc_separacao', pid=pid))
            return redirect(url_for('oc_ver', pid=pid))
        packs = _packs(db, ped['tipo'])
        for it in itens:
            it['pack'] = packs.get(it['ref_id'])
        db.close()
        return render_template('oc_conferir.html', ped=ped, itens=itens, TIPOS=TIPOS,
                               agora=datetime.now().strftime('%Y-%m-%d %H:%M'))

    def _entrada_estoque(db, ped, it, qtd_rec, agora, divisao=None):
        if not it['ref_id'] or qtd_rec <= 0:
            return
        obs = f'Pedido de compra #{ped["id"]} ({ped["fornecedor"]})'
        if ped['tipo'] == 'insumos':
            ins = db.execute('SELECT estoque_atual, estoque_central, fator_conversao FROM insumos WHERE id=?',
                             (it['ref_id'],)).fetchone()
            if not ins:
                return
            fator = ins['fator_conversao'] or 1
            if divisao is not None:
                add_coz, add_cen = divisao[0] * fator, divisao[1] * fator
            else:
                ped_tot = it['qtd_pedida'] or 0
                q_coz = (it['dist'].get('Cozinha', {}).get('qtd_pedida') or 0)
                prop_coz = (q_coz / ped_tot) if ped_tot else 1
                add_coz = qtd_rec * prop_coz * fator
                add_cen = qtd_rec * (1 - prop_coz) * fator
            coz0, cen0 = ins['estoque_atual'] or 0, ins['estoque_central'] or 0
            db.execute('UPDATE insumos SET estoque_atual=?, estoque_central=? WHERE id=?',
                       (round(coz0 + add_coz, 4), round(cen0 + add_cen, 4), it["ref_id"]))
            db.execute('''INSERT INTO insumo_ajuste_log (insumo_id, data, estoque_cozinha_antes, estoque_central_antes,
                          estoque_cozinha_depois, estoque_central_depois, obs) VALUES (?,?,?,?,?,?,?)''',
                       (it['ref_id'], agora[:10], coz0, cen0, coz0 + add_coz, cen0 + add_cen, obs))
        elif ped['tipo'] == 'cafe':
            ins = _cafe_ins(it['ref_id'])
            if ins:
                db.execute('''INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                              VALUES (?, 'Fornecedor', 'Central', ?, ?, ?)''',
                           (agora[:10], ins['nome'], round(qtd_rec * ins['tam_kg'], 4), _obs_cafe(ped['id'])))
        else:
            db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)+? WHERE id=?',
                       (qtd_rec, it['ref_id']))

    # ── Separação por PDV (revenda) ────────────────────────────────────────
    def _pdvs_sep(tipo):
        return [d for d in DESTINOS[tipo] if d != 'Central']

    @app.route('/compras-pedidos/separacao-conjunta', methods=['GET', 'POST'])
    def oc_separacao_conjunta():
        """Separa várias notas do mesmo tipo de uma vez, somando os produtos iguais."""
        ids = sorted({int(x) for x in request.args.get('ids', '').split(',') if x.strip().isdigit()})
        db = get_db(); init_tables(db)
        notas = [(p, i) for p, i in (_carregar(db, x) for x in ids) if p and p['status'] in ('recebido', 'separado')]  # ajustado fica fora
        tipos = {p['tipo'] for p, _ in notas}
        erro = ('Escolha pelo menos duas notas recebidas.' if len(notas) < 2 else
                'Só dá para juntar notas do mesmo tipo (revenda com revenda, café com café).' if len(tipos) > 1 or 'insumos' in tipos else None)
        if erro or all(p['status'] == 'separado' for p, _ in notas):
            db.close()
            flash(erro or 'Estas notas já estão baixadas 100%.', 'warning' if erro else 'info')
            return redirect(url_for('oc_lista'))
        tipo = tipos.pop()
        PDVS_SEP = _pdvs_sep(tipo)
        aqui = url_for('oc_separacao_conjunta', ids=','.join(str(p['id']) for p, _ in notas))
        grupos = _grupos_conjunta(notas, PDVS_SEP)
        if request.method == 'POST':
            f = request.form
            quem = f.get('separado_por', '').strip()
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            erros, feitos, reservados = [], [], {}
            if not quem:
                erros.append('Informe quem fez a separação.')
            elif any(g['abertos'] and f.get(f'assin_{g["id"]}') != g['assin'] for g in grupos):
                erros.append('Uma destas notas mudou enquanto a tela estava aberta. Nada foi gravado: confira e marque de novo.')
            for g in (grupos if not erros else []):
                gid = g['id']
                if not g['abertos']:
                    continue
                tudo = bool(f.get(f'ok_{gid}'))
                tot = {d: max(_f(f.get(f'sep_{gid}_{d}')) or 0, 0) for d in PDVS_SEP if not g['dist'][d].get('sep_em')}
                marcados = [d for d, q in tot.items() if q > TOL and (tudo or f.get(f'okp_{gid}_{d}'))]
                tot['Avaria'] = max(_f(f.get(f'avaria_{gid}')) or 0, 0)
                tot['Consumo'] = max(_f(f.get(f'consumo_{gid}')) or 0, 0)
                antes = {**g['sug'], 'Avaria': g['qtd_avaria'], 'Consumo': g['qtd_consumo']}
                mudou = g['iniciado'] and any(abs(q - antes[d]) > TOL for d, q in tot.items())
                if not (tudo or marcados or mudou):
                    continue
                al = _repartir(g, tot)
                passou = sum(i['enviado'] + sum(al[i['id']].values()) - (i['qtd_recebida'] or 0) for i in g['abertos'])
                outra = next((i for i in g['its'] if i['sep_em'] and i['saldo'] > TOL), None)
                if passou > TOL and outra:
                    erros.append(f'{g["nome"]}: a sobra está na nota #{outra["ped"]["id"]}, já concluída. '
                                 'Envie a diferença por "Nova separação do saldo" dessa nota.')
                    continue
                obs = (f.get(f'obsb_{gid}') or '').strip()
                for i in g['abertos']:
                    v = al[i['id']]
                    qs = {d: q for d, q in v.items() if d not in ('Avaria', 'Consumo')}
                    _separar_item(db, i['ped'], i, qs, [d for d in marcados if qs.get(d, 0) > TOL],
                                  v['Avaria'], v['Consumo'], obs, quem, agora)
                for d, q in tot.items():
                    if d in PDVS_SEP and d not in marcados and q > TOL:
                        reservados.setdefault(d, []).append(f'{g["nome"]} {q:g}')
                feitos.append(g['nome'])
            if erros or not feitos:
                db.rollback(); db.close()
                for e in erros or ['Marque o ✔ dos PDVs (ou do produto inteiro) que já foram separados.']:
                    flash(e, 'danger' if erros else 'warning')
                return redirect(aqui)
            fechadas = []
            for p, _ in notas:
                if p['status'] != 'separado' and not db.execute(
                        'SELECT 1 FROM oc_itens WHERE pedido_id=? AND sep_em IS NULL LIMIT 1', (p['id'],)).fetchone():
                    db.execute("UPDATE oc_pedidos SET status='separado', separado_por=?, separado_em=? WHERE id=?",
                               (quem, agora, p['id']))
                    fechadas.append(f'#{p["id"]}')
            env = _envios_criados(db, quem, agora)
            if env:
                flash('Separação montada. Folhas em espera para o estoque conferir: ' + ', '.join(env) + '.', 'info')
            db.commit()
            resta = db.execute(f"SELECT COUNT(*) FROM oc_pedidos WHERE status!='separado' AND id IN ({','.join('?' * len(notas))})",
                               [p['id'] for p, _ in notas]).fetchone()[0]
            db.close()
            flash(f'Separação registrada em {len(feitos)} produto(s).'
                  + (' Nota(s) baixada(s) 100%: ' + ', '.join(fechadas) + '.' if fechadas else '')
                  + (' Reservado: ' + '; '.join(f'{d}: {", ".join(x)}' for d, x in reservados.items()) + '.' if reservados else ''),
                  'warning' if resta else 'success')
            return redirect(aqui if resta else url_for('oc_lista'))
        grupos = _por_categoria(db, tipo, grupos)
        db.close()
        reservas = {}
        for g in grupos:
            for d in PDVS_SEP:
                if g['dist'][d]['qtd_reservada'] > TOL:
                    reservas.setdefault(d, []).append((g['nome'], g['dist'][d]['qtd_reservada']))
        forns = list(dict.fromkeys(p['fornecedor'] for p, _ in notas))
        return render_template('oc_separacao.html', ped={'id': 0, 'status': 'recebido', 'fornecedor': ' + '.join(forns)},
                               conjunta=[dict(p) for p, _ in notas], itens=grupos, pdvs=PDVS_SEP, usados=[], TIPOS=TIPOS,
                               n_sep=sum(1 for g in grupos if g['sep_em']), baixas=[], n_saldo=0, log=[], reservas=reservas)

    @app.route('/compras-pedidos/<int:pid>/separacao', methods=['GET', 'POST'])
    def oc_separacao(pid):
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped or ped['tipo'] == 'insumos':
            db.close(); return redirect(url_for('oc_lista'))
        PDVS_SEP = _pdvs_sep(ped['tipo'])
        if ped['status'] == 'ajustado':
            db.close()
            flash('Pedido fechado no ajuste de inventário: não há mais separação por ele.', 'info')
            return redirect(url_for('oc_ver', pid=pid))
        if ped['status'] == 'aberto':
            db.close()
            flash('Confira a entrega antes de separar.', 'warning')
            return redirect(url_for('oc_conferir', pid=pid))
        for it in itens:
            _planejar(it, PDVS_SEP)
        if request.method == 'POST':
            if ped['status'] == 'separado':
                db.close()
                flash('Este pedido já está baixado 100%.', 'info')
                return redirect(url_for('oc_separacao', pid=pid))
            f = request.form
            quem = f.get('separado_por', '').strip()
            if not quem:
                db.close()
                flash('Informe quem fez a separação.', 'danger')
                return redirect(url_for('oc_separacao', pid=pid))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            feitos, reservados = [], []
            so_reservar = f.get('acao') == 'reservar'
            for it in itens:
                iid = it['id']
                if it['sep_em']:
                    continue  # produto já separado por inteiro
                if so_reservar:
                    # "Só reservar": o digitado por PDV fica guardado para ele (sem ✔, sem folha); o resto não muda
                    qs = {d: max(_f(f.get(f'sep_{iid}_{d}')) or 0, 0) for d in PDVS_SEP
                          if not (it['dist'].get(d) or {}).get('sep_em')}
                    atual = {d: ((it['dist'].get(d) or {}).get('qtd_reservada') or 0) for d in qs}
                    if not any(q > TOL for q in qs.values()) and not any(v > TOL for v in atual.values()):
                        continue
                    if all(abs(q - atual[d]) <= TOL for d, q in qs.items()):
                        continue
                    reservados += _separar_item(db, ped, it, qs, [], it['qtd_avaria'] or 0, it['qtd_consumo'] or 0,
                                                None, quem, agora)
                    feitos.append(it['nome'])
                    continue
                tudo = bool(f.get(f'ok_{iid}'))
                qs = {d: max(_f(f.get(f'sep_{iid}_{d}')) or 0, 0) for d in PDVS_SEP
                      if not (it['dist'].get(d) or {}).get('sep_em')}
                agora_ok = [d for d, q in qs.items() if q > TOL and (tudo or f.get(f'okp_{iid}_{d}'))]
                avaria = max(_f(f.get(f'avaria_{iid}')) or 0, 0)
                consumo = max(_f(f.get(f'consumo_{iid}')) or 0, 0)
                mudou = it['iniciado'] and (
                    any(abs(q - it['sug'][d]) > TOL for d, q in qs.items())
                    or abs(avaria - (it['qtd_avaria'] or 0)) > TOL or abs(consumo - (it['qtd_consumo'] or 0)) > TOL)
                if not (tudo or agora_ok or mudou):
                    continue  # nada marcado neste produto: continua pendente
                reservados += _separar_item(db, ped, it, qs, agora_ok, avaria, consumo,
                                            (f.get(f'obsb_{iid}') or '').strip(), quem, agora)
                feitos.append(it['nome'])
            if not feitos:
                db.close()
                flash('Digite a quantidade de cada PDV que quer reservar.' if so_reservar
                      else 'Marque o ✔ dos PDVs (ou do produto inteiro) que já foram separados.', 'warning')
                return redirect(url_for('oc_separacao', pid=pid))
            if so_reservar:
                db.commit(); db.close()
                flash(f'Reservado ({len(feitos)} produto(s)): ' + '; '.join(reservados) + '. Para montar a separação depois, '
                      'use a tela Por PDV ou marque o ✔ aqui.', 'success')
                return redirect(url_for('oc_separacao', pid=pid))
            pend = db.execute('SELECT COUNT(*) FROM oc_itens WHERE pedido_id=? AND sep_em IS NULL', (pid,)).fetchone()[0]
            if pend == 0:
                db.execute("UPDATE oc_pedidos SET status='separado', separado_por=?, separado_em=? WHERE id=?",
                           (quem, agora, pid))
            env = _envios_criados(db, quem, agora)
            db.commit(); db.close()
            if env:
                flash('Separação montada. Folhas em espera para o estoque conferir: ' + ', '.join(env) + '.', 'info')
            if pend == 0:
                flash(f'{len(feitos)} produto(s) separado(s). Nota baixada 100%: tudo separado.', 'success')
            else:
                flash(f'Separação registrada em {len(feitos)} produto(s).'
                      + (' Reservado: ' + '; '.join(reservados) + '.' if reservados else '')
                      + f' Ainda falta(m) concluir {pend} produto(s) desta nota.', 'warning')
            return redirect(url_for('oc_separacao', pid=pid))
        itens = _por_categoria(db, ped['tipo'], itens)
        db.close()
        usados = [d for d in PDVS_SEP if any((it['dist'].get(d) or {}).get('qtd_separada') for it in itens)]
        n_sep = sum(1 for it in itens if it['sep_em'] or ped['status'] == 'separado')
        baixas = [it for it in itens if it['qtd_avaria'] or it['qtd_consumo'] or it['qtd_ajuste']]
        reservas = {}
        for it in itens:
            for d in PDVS_SEP:
                q = (it['dist'].get(d) or {}).get('qtd_reservada') or 0
                if q > TOL:
                    reservas.setdefault(d, []).append((it['nome'], q))
        n_saldo = sum(1 for it in itens if (it['sep_em'] or it['iniciado'] or ped['status'] == 'separado') and it['saldo'] > TOL)
        db2 = get_db()
        # o que já foi montado mas o estoque ainda não conferiu/despachou (folha em espera ou falta pendente)
        espera = {}
        for r in db2.execute('''SELECT l.item_id, e.pdv, e.id,
                                      CASE WHEN e.status='espera' THEN l.qtd
                                           WHEN e.status='pendente' AND l.falta_acao='depois' AND l.resolvido_em IS NULL
                                           THEN l.qtd_falta ELSE 0 END AS q
                               FROM oc_envio_itens l JOIN oc_envios e ON e.id=l.envio_id WHERE l.pedido_id=?''', (pid,)).fetchall():
            if r['q'] and r['q'] > TOL:
                x = espera.setdefault((r['item_id'], r['pdv']), {'q': 0, 'folhas': []})
                x['q'] += r['q']; x['folhas'].append(r['id'])
        for it in itens:
            it['espera'] = {d: espera.get((it['id'], d)) for d in PDVS_SEP}
        log = [dict(r) for r in db2.execute('''SELECT l.*, i.nome FROM oc_sep_log l JOIN oc_itens i ON i.id=l.item_id
                                               WHERE l.pedido_id=? AND l.rodada>1 ORDER BY l.em, i.nome''', (pid,)).fetchall()]
        db2.close()
        return render_template('oc_separacao.html', ped=ped, itens=itens, pdvs=PDVS_SEP,
                               usados=usados, TIPOS=TIPOS, n_sep=n_sep, baixas=baixas, n_saldo=n_saldo, log=log,
                               reservas=reservas,
                               na_central=_txt_central([(it['saldo'], it['unidade']) for it in itens])
                               if ped['status'] == 'separado' else '')

    def _log_sep(db, pid, iid, rodada, f, pdvs, avaria, consumo, quem, agora, campo='sep'):
        obs = (f.get(f'obsb_{iid}') or '').strip() or None
        for d in pdvs:
            q = _f(f.get(f'{campo}_{iid}_{d}')) or 0
            if q > 0:
                db.execute('INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs) VALUES (?,?,?,?,?,?,?,?)',
                           (pid, iid, rodada, d, q, quem, agora, None))
        for d, q in (('Avaria', avaria), ('Consumo interno', consumo)):
            if q > 0:
                db.execute('INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs) VALUES (?,?,?,?,?,?,?,?)',
                           (pid, iid, rodada, d, q, quem, agora, obs))

    @app.route('/compras-pedidos/<int:pid>/separacao/saldo', methods=['GET', 'POST'])
    def oc_separacao_saldo(pid):
        """Nova separação do que sobrou na Central de produtos desta nota já separados."""
        db = get_db(); init_tables(db)
        ped, itens = _carregar(db, pid)
        if not ped or ped['tipo'] == 'insumos':
            db.close(); return redirect(url_for('oc_lista'))
        if ped['status'] == 'ajustado':
            db.close(); return redirect(url_for('oc_ver', pid=pid))
        PDVS_SEP = _pdvs_sep(ped['tipo'])
        # também entra produto com separação começada e PDV ainda reservado (ex.: Aeroporto sem ✔):
        # a sobra livre já pode ir para os PDVs; o PDV com reserva pendente fica bloqueado aqui
        itens = [it for it in itens if (it['sep_em'] or it['iniciado'] or ped['status'] == 'separado') and it['saldo'] > TOL]
        for it in itens:
            it['bloq'] = [] if (it['sep_em'] or ped['status'] == 'separado') else [
                d for d in PDVS_SEP if (it['dist'].get(d) or {}).get('qtd_reservada') and it['dist'][d]['qtd_reservada'] > TOL
                and not it['dist'][d]['sep_em']]
            it['est_central'] = None
            if ped['tipo'] == 'revenda' and it['ref_id']:
                r = db.execute('SELECT estoque_atual FROM estoque_revenda WHERE id=?', (it['ref_id'],)).fetchone()
                it['est_central'] = r['estoque_atual'] if r else None
            it['rodadas'] = db.execute('SELECT COALESCE(MAX(rodada),1) FROM oc_sep_log WHERE item_id=?',
                                       (it['id'],)).fetchone()[0]
        if request.method == 'POST':
            f = request.form
            quem = f.get('separado_por', '').strip()
            if not quem:
                db.close(); flash('Informe quem fez a separação.', 'danger')
                return redirect(url_for('oc_separacao_saldo', pid=pid))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            feitos, erros = [], []
            for it in itens:
                if not f.get(f'ok_{it["id"]}'):
                    continue
                qs = {d: max(_f(f.get(f'add_{it["id"]}_{d}')) or 0, 0) for d in PDVS_SEP if d not in it['bloq']}
                avaria = max(_f(f.get(f'avaria_{it["id"]}')) or 0, 0)
                consumo = max(_f(f.get(f'consumo_{it["id"]}')) or 0, 0)
                total = sum(qs.values()) + avaria + consumo
                if total <= TOL:
                    continue
                if total > it['saldo'] + TOL:
                    erros.append(f'{it["nome"]} (saldo {it["saldo"]:g}, tentou {total:g})'); continue
                for d, q in qs.items():
                    if q <= 0:
                        continue
                    dist = it['dist'].get(d)
                    # o PDV fica com ✔ (sep_em): numa nota ainda em separação, a tela principal não mexe mais nele
                    if dist:
                        db.execute('''UPDATE oc_distrib SET qtd_separada=COALESCE(qtd_separada,0)+?, qtd_reservada=NULL,
                                      sep_em=COALESCE(sep_em,?), sep_por=COALESCE(sep_por,?) WHERE id=?''',
                                   (q, agora, quem, dist['id']))
                    else:
                        db.execute('''INSERT INTO oc_distrib (item_id, destino, qtd_pedida, qtd_separada, sep_em, sep_por)
                                      VALUES (?,?,0,?,?,?)''', (it['id'], d, q, agora, quem))
                    _envio_add(db, d, pid, it, q, quem, agora)
                    if ped['tipo'] == 'cafe' and _cafe_ins(it['ref_id']):
                        ins = _cafe_ins(it['ref_id'])
                        db.execute('''INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                                      VALUES (?, 'Central', ?, ?, ?, ?)''',
                                   (agora[:10], d, ins['nome'], round(q * ins['tam_kg'], 4), _obs_cafe(pid, True)))
                if ped['tipo'] == 'cafe' and avaria + consumo > 0 and _cafe_ins(it['ref_id']):
                    ins = _cafe_ins(it['ref_id'])
                    db.execute('''INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                                  VALUES (?, 'Avaria/consumo', 'Central', ?, ?, ?)''',
                               (agora[:10], ins['nome'], -round((avaria + consumo) * ins['tam_kg'], 4), _obs_cafe(pid, True)))
                if ped['tipo'] == 'revenda' and it['ref_id']:
                    db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)-? WHERE id=?',
                               (total, it['ref_id']))
                obs = (f.get(f'obsb_{it["id"]}') or '').strip()
                db.execute('''UPDATE oc_itens SET qtd_avaria=NULLIF(COALESCE(qtd_avaria,0)+?,0),
                              qtd_consumo=NULLIF(COALESCE(qtd_consumo,0)+?,0),
                              obs_baixa=CASE WHEN ?='' THEN obs_baixa ELSE TRIM(COALESCE(obs_baixa||' · ','')||?) END
                              WHERE id=?''', (avaria, consumo, obs, obs, it['id']))
                _log_sep(db, pid, it['id'], it['rodadas'] + 1, f, PDVS_SEP, avaria, consumo, quem, agora, campo='add')
                feitos.append(it['nome'])
            env = _envios_criados(db, quem, agora)
            db.commit(); db.close()
            if env:
                flash('Separação montada. Folhas em espera para o estoque conferir: ' + ', '.join(env) + '.', 'info')
            if erros:
                flash('Não separado (passa do saldo desta nota): ' + '; '.join(erros), 'danger')
            if feitos:
                flash(f'Nova separação de {len(feitos)} produto(s) registrada e tirada do Estoque Central.', 'success')
            elif not erros:
                flash('Marque o ✔ e informe a quantidade dos produtos desta nova separação.', 'warning')
            return redirect(url_for('oc_separacao_saldo', pid=pid) if not feitos else url_for('oc_separacao', pid=pid))
        itens = _por_categoria(db, ped['tipo'], itens)
        db.close()
        return render_template('oc_separacao_saldo.html', ped=ped, itens=itens, pdvs=PDVS_SEP, TIPOS=TIPOS)

    # ── Separações: uma folha por PDV; o estoque confere e despacha ───────────────
    ENV_STATUS = {'espera': 'Em espera', 'pendente': 'Pendente', 'concluida': 'Concluída', 'cancelada': 'Cancelada',
                  'ajustada': 'Ajustada'}

    def _envio(db, eid):
        e = db.execute('SELECT * FROM oc_envios WHERE id=?', (eid,)).fetchone()
        if not e:
            return None, []
        ls = [dict(r) for r in db.execute('''SELECT l.*, p.fornecedor, p.nf_numero, p.tipo, i.ref_id FROM oc_envio_itens l
                                             LEFT JOIN oc_itens i ON i.id=l.item_id
                                             JOIN oc_pedidos p ON p.id=l.pedido_id WHERE l.envio_id=? ORDER BY l.nome''',
                                          (eid,)).fetchall()]
        return dict(e), _linhas_por_categoria(db, ls)

    def _movimentos(db, pdv='', busca='', eid=None, limite=1500):
        """Movimentos do fluxo, do mais novo para o mais antigo, juntando os produtos que mudaram de etapa juntos."""
        w, par = ['1=1'], []
        if pdv:
            w.append('pdv=?'); par.append(pdv)
        if eid:
            # a folha e, antes dela, as reservas dos mesmos produtos que viraram a folha
            w.append("""(envio_id=? OR (envio_id IS NULL AND EXISTS (SELECT 1 FROM oc_fluxo x WHERE x.envio_id=? AND x.de='reservado'
                         AND x.item_id=oc_fluxo.item_id AND x.pdv=oc_fluxo.pdv AND x.id>oc_fluxo.id)))""")
            par += [eid, eid]
        rs = [dict(r) for r in db.execute(f"SELECT * FROM oc_fluxo WHERE {' AND '.join(w)} ORDER BY id DESC", par).fetchall()]
        if busca:
            rs = [r for r in rs if all(p in _sem_acento(r['nome']) for p in _sem_acento(busca).split())]
        mais, rs = len(rs) > limite, rs[:limite]
        grupos = {}
        for r in rs:
            g = grupos.setdefault((r['em'], r['por'], r['pdv'], r['de'], r['para'], r['envio_id'], r['obs']), {**r, 'itens': [], 'total': 0})
            g['itens'].append(r); g['total'] += r['qtd']
        for g in grupos.values():
            g['itens'].sort(key=lambda r: _sem_acento(r['nome']))
            g['notas'] = sorted({r['pedido_id'] for r in g['itens']})
        return list(grupos.values()), mais

    @app.route('/separacoes')
    def oc_envios():
        pdv = request.args.get('pdv', '')
        db = get_db(); init_tables(db)
        # aba "Reservado": o que está guardado na Central para cada PDV e ainda não virou folha
        porpdv = _por_pdv(db)
        reservas = {d: _linhas_por_categoria(db, v['reservado']) for d, v in porpdv.items() if v['reservado'] and (not pdv or d == pdv)}
        # aba "A separar": notas recebidas com planejado por PDV que ainda não foi separado nem reservado
        asep = {}
        for d, v in porpdv.items():
            if pdv and d != pdv:
                continue
            for l in v['planejado']:
                n = asep.setdefault(l['ped']['id'], {'ped': l['ped'], 'pdvs': [], 'itens': {}, 'un': 0})
                if d not in n['pdvs']:
                    n['pdvs'].append(d)
                n['itens'].setdefault(l['nome'], {'unidade': l['unidade'], 'ref_id': l['ref_id'], 'q': {}})['q'][d] = l['qtd']
                n['un'] += l['qtd']
        for n in asep.values():
            n['pdvs'].sort(key=PDVS_TODOS.index)
            n['linhas'] = _linhas_por_categoria(db, [{'nome': k, 'ped': n['ped'], 'qtd': sum(x['q'].values()), **x}
                                                     for k, x in n['itens'].items()])
        asep = dict(sorted(asep.items()))
        aba = request.args.get('aba') or ('asep' if asep else 'reservado' if reservas else 'espera')
        if aba not in ENV_STATUS and aba not in ('reservado', 'asep', 'fluxo'):
            aba = 'espera'
        filtro, par = (' AND pdv=?', (pdv,)) if pdv else ('', ())
        cont = {k: db.execute('SELECT COUNT(*) FROM oc_envios WHERE status=?' + filtro, (k,) + par).fetchone()[0]
                for k in ENV_STATUS}
        cont['reservado'] = len(reservas)
        cont['asep'] = len(asep)
        envs = [dict(r) for r in db.execute(
            '''SELECT e.*, COUNT(l.id) AS n_itens, SUM(l.qtd) AS total,
                      SUM(CASE WHEN l.falta_acao='depois' AND l.resolvido_em IS NULL THEN l.qtd_falta ELSE 0 END) AS falta_pend,
                      GROUP_CONCAT(DISTINCT l.pedido_id) AS notas
               FROM oc_envios e LEFT JOIN oc_envio_itens l ON l.envio_id=e.id
               WHERE e.status=?''' + filtro.replace('pdv', 'e.pdv') + '''
               GROUP BY e.id ORDER BY e.id ''' + ('DESC' if aba in ('concluida', 'cancelada') else ''),
            (aba,) + par).fetchall()]
        for e in envs:  # produtos da folha, para abrir na própria lista
            e['linhas'] = _envio(db, e['id'])[1]
        busca = (request.args.get('q') or '').strip()
        movs, mais = _movimentos(db, pdv, busca) if aba == 'fluxo' else ([], False)
        pdvs = sorted({r[0] for r in db.execute('SELECT DISTINCT pdv FROM oc_envios').fetchall()}
                      | {d for d, v in porpdv.items() if v['reservado'] or v['planejado']})
        db.close()
        return render_template('oc_envios.html', envs=envs, aba=aba, pdv=pdv, pdvs=pdvs, cont=cont, ENV_STATUS=ENV_STATUS,
                               reservas=reservas, asep=asep, movs=movs, mais=mais, busca=busca, FLUXO=FLUXO)

    @app.route('/separacoes/<int:eid>', methods=['GET', 'POST'])
    def oc_envio(eid):
        db = get_db(); init_tables(db)
        e, ls = _envio(db, eid)
        if not e:
            db.close(); return redirect(url_for('oc_envios'))
        if request.method == 'POST':
            f = request.form
            acao = f.get('acao')
            quem = (f.get('quem') or '').strip()
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            volta = redirect(url_for('oc_envio', eid=eid))
            if not quem:
                db.close(); flash('Informe quem está fazendo.', 'danger'); return volta
            if acao == 'concluir' and e['status'] == 'espera':
                erros, plano = [], []
                for l in ls:
                    c = _f(f.get(f'conf_{l["id"]}'))
                    if c is None or c < 0:
                        erros.append(f'{l["nome"]}: informe a quantidade conferida'); continue
                    if c > l['qtd'] + TOL:
                        erros.append(f'{l["nome"]}: conferido {c:g} é mais do que o montado ({l["qtd"]:g})'); continue
                    falta = round(l['qtd'] - c, 4)
                    como = f.get(f'acao_{l["id"]}') if falta > TOL else None
                    if falta > TOL and como not in ('depois', 'central'):
                        erros.append(f'{l["nome"]}: faltou {falta:g}; escolha "Mandar depois" ou "Devolver para a Central"'); continue
                    plano.append((l, c, falta, como))
                if erros:
                    db.close(); flash('Nada foi gravado. ' + '; '.join(erros) + '.', 'danger'); return volta
                for l, c, falta, como in plano:
                    db.execute('UPDATE oc_envio_itens SET qtd_conferida=?, qtd_falta=?, falta_acao=? WHERE id=?',
                               (c, falta if falta > TOL else None, como, l['id']))
                    base = (db, agora, quem, e['pdv'], l['pedido_id'], l['item_id'], l['nome'], l['unidade'])
                    _fluxo(*base, c, 'espera', 'concluida', eid)
                    if como == 'depois':
                        _fluxo(*base, falta, 'espera', 'pendente', eid, 'faltou na conferência')
                    if como == 'central':
                        _envio_devolver(db, eid, e['pdv'], l['pedido_id'], l['item_id'], falta, quem, agora,
                                        'faltou na conferência')
                        db.execute('UPDATE oc_envio_itens SET resolvido_por=?, resolvido_em=? WHERE id=?',
                                   (quem, agora, l['id']))
                pend = any(como == 'depois' for _, _, _, como in plano)
                db.execute('UPDATE oc_envios SET status=?, conferido_por=?, conferido_em=?, obs=? WHERE id=?',
                           ('pendente' if pend else 'concluida', quem, agora, (f.get('obs') or '').strip() or None, eid))
                db.commit(); db.close()
                flash(f'Separação #{eid} ({e["pdv"]}) ' + ('conferida com falta: ficou Pendente.' if pend
                                                           else 'conferida e concluída.'), 'warning' if pend else 'success')
                return redirect(url_for('oc_envios', aba='pendente' if pend else 'espera'))
            if acao == 'resolver' and e['status'] == 'pendente':
                l = next((x for x in ls if str(x['id']) == f.get('linha') and x['falta_acao'] == 'depois'
                          and not x['resolvido_em']), None)
                como = f.get('como')
                if not l or como not in ('enviado', 'central'):
                    db.close(); return volta
                if como == 'central':
                    _envio_devolver(db, eid, e['pdv'], l['pedido_id'], l['item_id'], l['qtd_falta'], quem, agora,
                                    'pendência devolvida', 'pendente')
                    db.execute("UPDATE oc_envio_itens SET falta_acao='central', resolvido_por=?, resolvido_em=? WHERE id=?",
                               (quem, agora, l['id']))
                else:
                    _fluxo(db, agora, quem, e['pdv'], l['pedido_id'], l['item_id'], l['nome'], l['unidade'], l['qtd_falta'],
                           'pendente', 'concluida', eid, 'falta enviada')
                    db.execute('UPDATE oc_envio_itens SET qtd_conferida=qtd, resolvido_por=?, resolvido_em=? WHERE id=?',
                               (quem, agora, l['id']))
                if not db.execute("""SELECT 1 FROM oc_envio_itens WHERE envio_id=? AND falta_acao='depois'
                                     AND resolvido_em IS NULL""", (eid,)).fetchone():
                    db.execute("UPDATE oc_envios SET status='concluida' WHERE id=?", (eid,))
                db.commit(); db.close()
                flash(f'{l["nome"]}: ' + ('falta enviada.' if como == 'enviado' else 'falta devolvida para a Central.'), 'success')
                return volta
            if acao == 'cancelar' and e['status'] == 'espera':
                for l in ls:
                    _envio_devolver(db, eid, e['pdv'], l['pedido_id'], l['item_id'], l['qtd'], quem, agora,
                                    'separação cancelada')
                db.execute("UPDATE oc_envios SET status='cancelada', conferido_por=?, conferido_em=?, obs=? WHERE id=?",
                           (quem, agora, (f.get('obs') or '').strip() or 'Cancelada', eid))
                db.commit(); db.close()
                flash(f'Separação #{eid} cancelada: os produtos voltaram para o saldo da Central.', 'success')
                return redirect(url_for('oc_envios'))
            db.close(); return volta
        movs = _movimentos(db, eid=eid)[0][::-1]
        db.close()
        return render_template('oc_envio.html', e=e, ls=ls, ENV_STATUS=ENV_STATUS, movs=movs, FLUXO=FLUXO)

    @app.route('/compras-pedidos/ajuste-geral-revenda', methods=['POST'])
    def oc_ajuste_geral_revenda():
        """Ajuste geral de inventário da revenda (pedido do usuário em 23/12/2026): zera o estoque de revenda da
        Central, fecha como Ajustado os pedidos de revenda recebidos/separados e as folhas em espera/pendentes.
        Os pedidos aguardando entrega continuam como estão. Guarda o estoque de antes em oc_ajuste_geral."""
        f = request.form
        quem = (f.get('quem') or '').strip()
        if not quem or f.get('confirmo') != 'ZERAR CENTRAL REVENDA':
            return jsonify({'ok': False, 'erro': 'informe quem e a confirmação'}), 400
        db = get_db(); init_tables(db)
        db.execute("""CREATE TABLE IF NOT EXISTS oc_ajuste_geral (id INTEGER PRIMARY KEY AUTOINCREMENT, em TEXT, por TEXT,
                      ref_id INTEGER, nome TEXT, estoque_antes REAL)""")
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        antes = db.execute("""SELECT id, nome, estoque_atual FROM estoque_revenda
                              WHERE pdv='Central' AND COALESCE(estoque_atual,0)!=0""").fetchall()
        for r in antes:
            db.execute('INSERT INTO oc_ajuste_geral (em, por, ref_id, nome, estoque_antes) VALUES (?,?,?,?,?)',
                       (agora, quem, r['id'], r['nome'], r['estoque_atual']))
        db.execute("UPDATE estoque_revenda SET estoque_atual=0 WHERE pdv='Central' AND COALESCE(estoque_atual,0)!=0")
        peds = db.execute("""SELECT id, status FROM oc_pedidos WHERE tipo='revenda' AND status IN ('recebido','separado')""").fetchall()
        motivo = 'Ajuste geral de inventário: estoque de revenda da Central zerado para recontagem'
        for p in peds:
            db.execute("UPDATE oc_pedidos SET status='ajustado' WHERE id=?", (p['id'],))
            db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                       (p['id'], 'ajustado', quem, motivo, f'status anterior: {p["status"]}', agora))
        envs = db.execute("SELECT id FROM oc_envios WHERE status IN ('espera','pendente')").fetchall()
        for e in envs:
            ev, ls = _envio(db, e['id'])
            for l in ls:
                pend = ev['status'] == 'pendente'
                if not pend or (l['falta_acao'] == 'depois' and not l['resolvido_em']):
                    _fluxo(db, agora, quem, ev['pdv'], l['pedido_id'], l['item_id'], l['nome'], l['unidade'],
                           l['qtd_falta'] if pend else l['qtd'], ev['status'], 'ajustada', ev['id'], 'ajuste geral de inventário')
            db.execute("UPDATE oc_envios SET status='ajustada', conferido_por=?, conferido_em=?, obs=? WHERE id=?",
                       (quem, agora, 'Fechada no ajuste geral de inventário (Central zerada e recontada)', e['id']))
        db.commit(); db.close()
        return jsonify({'ok': True, 'produtos_zerados': len(antes), 'unidades': sum(r['estoque_atual'] for r in antes),
                        'pedidos_ajustados': [p['id'] for p in peds], 'folhas_ajustadas': [e['id'] for e in envs]})

    @app.route('/compras-pedidos/nota-inventario', methods=['POST'])
    def oc_nota_inventario():
        """Cria uma nota de revenda já recebida com o estoque contado na Central que não tem nota por trás
        (pedido do usuário em 24/12/2026, depois do ajuste geral). NÃO mexe no estoque: só registra a origem,
        para o saldo poder ser separado por PDV."""
        f = request.form
        quem = (f.get('quem') or '').strip()
        forn = (f.get('fornecedor') or '').strip() or 'Contagem de inventário'
        if not quem or f.get('confirmo') != 'CRIAR NOTA DE INVENTARIO':
            return jsonify({'ok': False, 'erro': 'informe quem e a confirmação'}), 400
        db = get_db(); init_tables(db)
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        itens = _sem_nota(db)
        tela = f.get('tela') == '1'    # botão de Pedidos de Compra: só os produtos marcados, e volta para a separação
        if tela:
            forn = f'Contagem de inventário {agora[8:10]}/{agora[5:7]}'
            marcados = set(f.getlist('ref'))
            itens = [(r, q) for r, q in itens if str(r['id']) in marcados]
            if not itens:
                db.close()
                flash('Nenhum produto para incluir: marque pelo menos um (ou a nota já foi criada).', 'warning')
                return redirect(url_for('oc_lista'))
        if not itens:
            db.close(); return jsonify({'ok': False, 'erro': 'nenhum estoque sem nota na Central'}), 400
        pid = db.execute("""INSERT INTO oc_pedidos (tipo, fornecedor, data_pedido, data_prevista, status, obs,
                                                    recebido_por, recebido_em, obs_recebimento)
                            VALUES ('revenda', ?, ?, ?, 'recebido', ?, ?, ?, ?)""",
                         (forn, agora[:10], agora[:10],
                          'Estoque contado na Central depois do ajuste geral (sem nota de compra); registrado para separar por PDV',
                          quem, agora, 'Nota de inventário: o estoque já estava lançado na Central, nada foi somado')).lastrowid
        for r, q in itens:
            db.execute("""INSERT INTO oc_itens (pedido_id, ref_id, nome, unidade, qtd_pedida, preco_unit, qtd_recebida,
                                                preco_nf, preco_bruto, revisado)
                          VALUES (?,?,?,?,?,?,?,?,?,1)""",
                       (pid, r['id'], r['nome'], r['unidade'] or 'un', q, r['preco'], q, r['preco'], r['preco']))
        db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                   (pid, 'nota_inventario', quem, 'Nota criada a partir do estoque contado na Central',
                    f'{len(itens)} produtos, {sum(q for _, q in itens):g} unidades', agora))
        db.commit(); db.close()
        if tela:
            flash(f'Nota #{pid} criada com {len(itens)} produto(s). O estoque da Central não mudou. '
                  'Agora digite as quantidades por PDV e use Só reservar ou Confirmar separação.', 'success')
            return redirect(url_for('oc_separacao', pid=pid))
        return jsonify({'ok': True, 'pedido': pid, 'produtos': len(itens), 'unidades': sum(q for _, q in itens)})

    @app.route('/separacoes/desfazer-reserva/<pdv>', methods=['POST'])
    def oc_desfazer_reserva(pdv):
        """Desfaz a reserva de um PDV: o produto volta para o estoque da Central e a nota volta para "A separar"
        com o planejado de antes (pedido do usuário em 24/12/2026)."""
        f = request.form
        quem = (f.get('quem') or '').strip()
        if not quem:
            flash('Informe quem está desfazendo a reserva.', 'danger')
            return redirect(url_for('oc_envios', aba='reservado'))
        db = get_db(); init_tables(db)
        marc = set(f.getlist('item'))
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        feitos = []
        for l in _por_pdv(db, pdv)[pdv]['reservado']:
            it, ped, q = l['it'], l['ped'], l['qtd']
            if marc and str(it['id']) not in marc:
                continue
            db.execute('UPDATE oc_distrib SET qtd_reservada=NULL WHERE item_id=? AND destino=?', (it['id'], pdv))
            _fluxo(db, agora, quem, pdv, ped['id'], it['id'], it['nome'], it['unidade'], q, 'reservado',
                   'asep' if (it['dist'][pdv].get('qtd_pedida') or 0) > TOL else 'central', None, 'reserva desfeita')
            if ped['tipo'] == 'revenda' and it['ref_id']:
                db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)+? WHERE id=?', (q, it['ref_id']))
            elif ped['tipo'] == 'cafe':
                ins = _cafe_ins(it['ref_id'])
                if ins:
                    db.execute("""INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                                  VALUES (?,?,?,?,?,?)""", (agora[:10], 'Reserva', 'Central', ins['nome'],
                                                            round(q * ins['tam_kg'], 4), _obs_cafe(ped['id'], True)))
            db.execute('INSERT INTO oc_historico (pedido_id, evento, por, motivo, detalhe, em) VALUES (?,?,?,?,?,?)',
                       (ped['id'], 'reserva_desfeita', quem, f'Reserva do {pdv} desfeita', f'{it["nome"]}: {q:g}', agora))
            feitos.append(f'{it["nome"]} {q:g}')
        db.commit(); db.close()
        if feitos:
            flash(f'Reserva do {pdv} desfeita: ' + ', '.join(feitos) + '. Voltou para o estoque da Central; '
                  'a nota volta para "A separar" com o planejado.', 'success')
        else:
            flash(f'Nada reservado para o {pdv}.', 'warning')
        return redirect(url_for('oc_envios'))

    # ── Por PDV: o que está reservado / planejado / a caminho para cada PDV ──────────
    PDVS_TODOS = _pdvs_sep('revenda')

    def _por_pdv(db, pdv=None):
        """Linhas por PDV: reservado (já separado na Central, esperando sair), planejado em nota recebida
        e ainda não separada, e em pedido aguardando entrega."""
        res = {d: {'reservado': [], 'planejado': [], 'caminho': []} for d in PDVS_TODOS}
        for p in db.execute("""SELECT id FROM oc_pedidos WHERE tipo IN ('revenda','cafe')
                               AND status IN ('aberto','recebido') ORDER BY id""").fetchall():
            ped, itens = _carregar(db, p['id'])
            pdvs = _pdvs_sep(ped['tipo'])
            for it in itens:
                for d in pdvs:
                    if pdv and d != pdv:
                        continue
                    x = it['dist'].get(d) or {}
                    linha = {'ped': ped, 'it': it, 'nome': it['nome'], 'unidade': it['unidade'], 'ref_id': it['ref_id']}
                    if ped['status'] == 'aberto':
                        if (x.get('qtd_pedida') or 0) > TOL:
                            res[d]['caminho'].append({**linha, 'qtd': x['qtd_pedida']})
                    elif it['sep_em'] or x.get('sep_em'):
                        continue
                    elif (x.get('qtd_reservada') or 0) > TOL:
                        res[d]['reservado'].append({**linha, 'qtd': x['qtd_reservada']})
                    elif x.get('qtd_reservada') is None and (x.get('qtd_pedida') or 0) > TOL:
                        # (vale também para produto já começado: reserva desfeita de um PDV volta a ser planejado)
                        res[d]['planejado'].append({**linha, 'qtd': x['qtd_pedida']})
        return res

    @app.route('/compras-pedidos/pdv/<pdv>', methods=['GET', 'POST'])
    def oc_por_pdv(pdv):
        if pdv not in PDVS_TODOS:
            return redirect(url_for('oc_lista'))
        db = get_db(); init_tables(db)
        if request.method == 'POST':
            f = request.form
            quem = (f.get('quem') or '').strip()
            marc = set(f.getlist('item'))
            if not quem:
                db.close(); flash('Informe quem montou a separação.', 'danger')
                return redirect(url_for('oc_por_pdv', pdv=pdv))
            if not marc:
                db.close(); flash('Marque os produtos que vão nesta separação.', 'warning')
                return redirect(url_for('oc_por_pdv', pdv=pdv))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            feitos, notas = [], set()
            for l in _por_pdv(db, pdv)[pdv]['reservado']:
                it, ped = l['it'], l['ped']
                if str(it['id']) not in marc:
                    continue
                pdvs = _pdvs_sep(ped['tipo'])
                _planejar(it, pdvs)
                # mantém como estão os outros PDVs ainda abertos deste produto; só este recebe o ✔
                qs = {d: it['sug'][d] for d in pdvs if not (it['dist'].get(d) or {}).get('sep_em')}
                qs[pdv] = l['qtd']
                _separar_item(db, ped, it, qs, [pdv], it['qtd_avaria'] or 0, it['qtd_consumo'] or 0, None, quem, agora)
                feitos.append(f'{it["nome"]} {l["qtd"]:g}'); notas.add(ped['id'])
            fechadas = []
            for pid in sorted(notas):
                if not db.execute('SELECT 1 FROM oc_itens WHERE pedido_id=? AND sep_em IS NULL', (pid,)).fetchone():
                    db.execute("UPDATE oc_pedidos SET status='separado', separado_por=?, separado_em=? WHERE id=? AND status!='separado'",
                               (quem, agora, pid))
                    fechadas.append(f'#{pid}')
            env = _envios_criados(db, quem, agora)
            db.commit(); db.close()
            flash(f'Separação montada para {pdv}: ' + ', '.join(feitos) + '.'
                  + (' Nota(s) baixada(s) 100%: ' + ', '.join(fechadas) + '.' if fechadas else '')
                  + (' Folha em espera para o estoque conferir: ' + ', '.join(env) + '.' if env else ''), 'success')
            return redirect(url_for('oc_envio', eid=int(env[0].split('#')[1]), imprimir=1 if f.get('imprimir') else None)
                            if env else url_for('oc_por_pdv', pdv=pdv))
        dados = _por_pdv(db)
        dados[pdv] = {k: _linhas_por_categoria(db, v) for k, v in dados[pdv].items()}
        db.close()
        cont = {d: len(v['reservado']) + len(v['planejado']) + len(v['caminho']) for d, v in dados.items()}
        return render_template('oc_por_pdv.html', pdv=pdv, d=dados[pdv], pdvs=PDVS_TODOS, cont=cont, TIPOS=TIPOS)

    # ── Separar por produto: o saldo livre sai das notas mais antigas primeiro ──────
    def _fontes_produto(db, tipo, ref):
        """Notas com saldo livre do produto, da mais antiga para a mais nova.
        Devolve (grupo, livre, fontes usáveis, notas que pedem a separação normal antes)."""
        g = _saldo_livre(db, todos=True).get((tipo, ref))
        if not g:
            return None, 0, [], []
        da_nota = sum(n['qtd'] for n in g['notas'])
        livre = round(da_nota if g['central'] is None else min(da_nota, g['central'] - g['plano']), 4)
        pdvs = _pdvs_sep(tipo)
        fontes, outras = [], []
        for n in g['notas']:
            ped, itens = _carregar(db, n['id'])
            it = next((i for i in itens if i['id'] == n['item_id']), None)
            if not it:
                continue
            plano = sum((it['dist'].get(d) or {}).get('qtd_pedida') or 0 for d in pdvs)
            if not (it['sep_em'] or it['iniciado'] or ped['status'] == 'separado') and plano > TOL:
                outras.append({'ped': ped, 'qtd': n['qtd']})   # tem PDV planejado: separar pela nota primeiro
                continue
            bloq = [] if (it['sep_em'] or ped['status'] == 'separado') else [
                d for d in pdvs if ((it['dist'].get(d) or {}).get('qtd_reservada') or 0) > TOL and not it['dist'][d]['sep_em']]
            fontes.append({'ped': ped, 'it': it, 'qtd': round(min(n['qtd'], it['saldo']), 4), 'bloq': bloq, 'dias': n['dias']})
        return g, livre, fontes, outras

    @app.route('/compras-pedidos/separar-produto', methods=['GET', 'POST'])
    def oc_separar_produto():
        tipo = request.values.get('tipo', 'revenda')
        try:
            ref = int(request.values.get('ref', ''))
        except ValueError:
            return redirect(url_for('oc_lista'))
        if tipo not in ('revenda', 'cafe'):
            return redirect(url_for('oc_lista'))
        db = get_db(); init_tables(db)
        g, livre, fontes, outras = _fontes_produto(db, tipo, ref)
        PDVS_SEP = _pdvs_sep(tipo)
        if not g:
            db.close(); flash('Este produto não tem saldo de nota na Central.', 'info')
            return redirect(url_for('oc_lista'))
        if request.method == 'POST':
            f = request.form
            quem = (f.get('separado_por') or '').strip()
            if not quem:
                db.close(); flash('Informe quem fez a separação.', 'danger')
                return redirect(url_for('oc_separar_produto', tipo=tipo, ref=ref))
            qs = {d: max(_f(f.get(f'q_{d}')) or 0, 0) for d in PDVS_SEP}
            total = round(sum(qs.values()), 4)
            if total <= TOL:
                db.close(); flash('Informe quanto vai para cada PDV.', 'warning')
                return redirect(url_for('oc_separar_produto', tipo=tipo, ref=ref))
            cabe = round(min(livre, sum(x['qtd'] for x in fontes)), 4)
            if total > cabe + TOL:
                db.close(); flash(f'Nada foi separado: o saldo livre é {cabe:g} e a soma dos PDVs deu {total:g}.', 'danger')
                return redirect(url_for('oc_separar_produto', tipo=tipo, ref=ref))
            # reparte: cada PDV tira das notas mais antigas primeiro (pulando a nota em que ele tem reserva pendente)
            resto = {id(x): x['qtd'] for x in fontes}
            aloc = {id(x): {} for x in fontes}
            for d, q in qs.items():
                for x in fontes:
                    if q <= TOL:
                        break
                    if d in x['bloq'] or resto[id(x)] <= TOL:
                        continue
                    t = round(min(q, resto[id(x)]), 4)
                    aloc[id(x)][d] = aloc[id(x)].get(d, 0) + t
                    resto[id(x)] = round(resto[id(x)] - t, 4); q = round(q - t, 4)
                if q > TOL:
                    db.close(); flash(f'Nada foi separado: faltou saldo para {d} ({q:g}); a única nota com saldo tem reserva pendente para esse PDV.', 'danger')
                    return redirect(url_for('oc_separar_produto', tipo=tipo, ref=ref))
            agora = datetime.now().strftime('%Y-%m-%d %H:%M')
            usadas = []
            for x in fontes:
                a = {d: q for d, q in aloc[id(x)].items() if q > TOL}
                if not a:
                    continue
                ped, it = x['ped'], x['it']
                rodada = db.execute('SELECT COALESCE(MAX(rodada),1)+1 FROM oc_sep_log WHERE item_id=?', (it['id'],)).fetchone()[0]
                for d, q in a.items():
                    dist = it['dist'].get(d)
                    if dist:
                        db.execute('''UPDATE oc_distrib SET qtd_separada=COALESCE(qtd_separada,0)+?, qtd_reservada=NULL,
                                      sep_em=COALESCE(sep_em,?), sep_por=COALESCE(sep_por,?) WHERE id=?''',
                                   (q, agora, quem, dist['id']))
                    else:
                        db.execute('''INSERT INTO oc_distrib (item_id, destino, qtd_pedida, qtd_separada, sep_em, sep_por)
                                      VALUES (?,?,0,?,?,?)''', (it['id'], d, q, agora, quem))
                    db.execute('''INSERT INTO oc_sep_log (pedido_id, item_id, rodada, destino, qtd, por, em, obs)
                                  VALUES (?,?,?,?,?,?,?,?)''', (ped['id'], it['id'], rodada, d, q, quem, agora, 'Separação por produto'))
                    _envio_add(db, d, ped['id'], it, q, quem, agora)
                    if tipo == 'cafe' and _cafe_ins(it['ref_id']):
                        ins = _cafe_ins(it['ref_id'])
                        db.execute('''INSERT INTO cafe_estoque_entradas (data, origem, local, insumo, qtd_kg, obs)
                                      VALUES (?, 'Central', ?, ?, ?, ?)''',
                                   (agora[:10], d, ins['nome'], round(q * ins['tam_kg'], 4), _obs_cafe(ped['id'], True)))
                if tipo == 'revenda' and it['ref_id']:
                    db.execute('UPDATE estoque_revenda SET estoque_atual=COALESCE(estoque_atual,0)-? WHERE id=?',
                               (sum(a.values()), it['ref_id']))
                if not it['sep_em'] and not it['iniciado']:
                    # nota ainda não separada e sem nada planejado para PDV: este envio conclui o produto nela
                    db.execute('UPDATE oc_itens SET sep_em=?, sep_por=? WHERE id=?', (agora, quem, it['id']))
                    if not db.execute('SELECT 1 FROM oc_itens WHERE pedido_id=? AND sep_em IS NULL', (ped['id'],)).fetchone():
                        db.execute("UPDATE oc_pedidos SET status='separado', separado_por=?, separado_em=? WHERE id=? AND status!='separado'",
                                   (quem, agora, ped['id']))
                usadas.append(f"#{ped['id']} {ped['fornecedor']}: " + ', '.join(f'{d} {q:g}' for d, q in a.items()))
            env = _envios_criados(db, quem, agora)
            db.commit(); db.close()
            if env:
                flash('Folhas em espera para o estoque conferir: ' + ', '.join(env) + '.', 'info')
            flash(f'{g["nome"]}: {total:g} separado(s), tirado(s) das notas mais antigas — ' + '; '.join(usadas) + '.', 'success')
            return redirect(url_for('oc_lista'))
        db.close()
        return render_template('oc_separar_produto.html', g=g, livre=livre, fontes=fontes, outras=outras,
                               pdvs=PDVS_SEP, tipo=tipo, ref=ref, TIPOS=TIPOS)

    # ── Alertas de divergência (comprador) ─────────────────────────────────
    @app.route('/compras-pedidos/divergencias')
    def oc_divergencias():
        db = get_db(); init_tables(db)
        ver_todas = request.args.get('todas') == '1'
        rows = db.execute('''SELECT i.*, p.fornecedor, p.tipo, p.recebido_em, p.recebido_por, p.nf_numero
                             FROM oc_itens i JOIN oc_pedidos p ON p.id=i.pedido_id
                             WHERE p.status!='aberto' ORDER BY p.recebido_em DESC, i.id''').fetchall()
        lista = []
        for r in rows:
            if not _divergente(r):
                continue
            if r['revisado'] and not ver_todas:
                continue
            d = dict(r)
            d['dif_qtd'] = (r['qtd_recebida'] or 0) - (r['qtd_pedida'] or 0)
            d['dif_preco'] = (None if r['preco_nf'] is None or r['preco_unit'] is None
                              else r['preco_nf'] - r['preco_unit'])
            d['impacto'] = ((r['qtd_recebida'] or 0) * (r['preco_nf'] if r['preco_nf'] is not None else (r['preco_unit'] or 0))
                            - (r['qtd_pedida'] or 0) * (r['preco_unit'] or 0))
            lista.append(d)
        aprov = _aprovador(db)
        db.close()
        return render_template('oc_divergencias.html', itens=lista, ver_todas=ver_todas, TIPOS=TIPOS, aprov=aprov)

    # ── Aprovação de divergência: só quem tem a senha (pedido do Antonio em 24/12/2026) ──────────
    # A senha nunca é gravada: só o hash (werkzeug), na tabela oc_config.
    def _aprovador(db):
        r = dict(db.execute("SELECT chave, valor FROM oc_config WHERE chave IN ('div_senha','div_nome')").fetchall())
        return {'tem_senha': bool(r.get('div_senha')), 'nome': r.get('div_nome') or ''}

    def _senha_ok(db, senha):
        from werkzeug.security import check_password_hash
        r = db.execute("SELECT valor FROM oc_config WHERE chave='div_senha'").fetchone()
        return bool(r and senha and check_password_hash(r[0], senha))

    @app.route('/compras-pedidos/divergencias/senha', methods=['POST'])
    def oc_div_senha():
        from werkzeug.security import generate_password_hash
        f = request.form
        db = get_db(); init_tables(db)
        aprov = _aprovador(db)
        nome, nova, conf = (f.get('nome') or '').strip(), f.get('nova') or '', f.get('confirma') or ''
        if aprov['tem_senha'] and not _senha_ok(db, f.get('atual')):
            db.close(); flash('Senha atual incorreta. Nada foi alterado.', 'danger')
            return redirect(url_for('oc_divergencias'))
        if not nome or len(nova) < 4 or nova != conf:
            db.close(); flash('Informe o nome de quem aprova e a senha nova duas vezes, iguais (mínimo 4 caracteres).', 'danger')
            return redirect(url_for('oc_divergencias'))
        db.execute("INSERT OR REPLACE INTO oc_config (chave, valor) VALUES ('div_senha', ?)", (generate_password_hash(nova),))
        db.execute("INSERT OR REPLACE INTO oc_config (chave, valor) VALUES ('div_nome', ?)", (nome,))
        db.commit(); db.close()
        flash(f'Senha de aprovação {"alterada" if aprov["tem_senha"] else "criada"}. Só quem souber a senha aprova divergências (aprovador: {nome}).', 'success')
        return redirect(url_for('oc_divergencias'))

    @app.route('/compras-pedidos/divergencias/aprovar', methods=['POST'])
    def oc_div_aprovar():
        f = request.form
        db = get_db(); init_tables(db)
        aprov = _aprovador(db)
        ids = [int(x) for x in f.getlist('item') if x.isdigit()]
        if f.get('so'):
            ids = [int(f['so'])]
        if not aprov['tem_senha']:
            db.close(); flash('Crie primeiro a senha de aprovação.', 'warning')
            return redirect(url_for('oc_divergencias'))
        if not ids:
            db.close(); flash('Marque as divergências que quer aprovar.', 'warning')
            return redirect(url_for('oc_divergencias'))
        if not _senha_ok(db, f.get('senha')):
            db.close(); flash('Senha incorreta. Nenhuma divergência foi aprovada.', 'danger')
            return redirect(url_for('oc_divergencias'))
        agora = datetime.now().strftime('%Y-%m-%d %H:%M')
        for iid in ids:
            db.execute('UPDATE oc_itens SET revisado=1, revisado_em=?, revisado_por=?, obs_revisao=? WHERE id=? AND COALESCE(revisado,0)=0',
                       (agora, aprov['nome'], (f.get(f'obs_{iid}') or '').strip() or None, iid))
        db.commit(); db.close()
        flash(f'{len(ids)} divergência(s) aprovada(s) por {aprov["nome"]}.', 'success')
        return redirect(url_for('oc_divergencias'))

    @app.route('/compras-pedidos/item/<int:iid>/revisar', methods=['POST'])
    def oc_revisar(iid):
        # sem senha não aprova mais: o caminho é /compras-pedidos/divergencias/aprovar
        flash('Para aprovar a divergência, use a senha de aprovação na tela de Divergências.', 'warning')
        return redirect(url_for('oc_divergencias'))
