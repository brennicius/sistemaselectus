"""Correção única (29/12/2026): o servidor online gravava a hora em UTC, 3 horas adiantada, de 14/09 até a
publicação de 29/12 às 13:17. Tira 3 horas só do que é comprovadamente desse período e guarda o valor original
de cada registro em hora_corrigida. NÃO entram, de propósito:
- estoque_movimentos, local_revisado_em, documentos: sempre gravaram a hora certa;
- historico_precos_revenda: fica em UTC e a tela já desconta as 3 horas;
- oc_pedidos.criado_em: dá nome à pasta dos arquivos da nota fiscal;
- registros_producao.criado_em: comparado com um corte em UTC."""
from datetime import datetime, timedelta

SERVIDOR = '2026-09-10'            # antes disso o sistema rodava no computador da loja, na hora certa
PUBLICADO = '2026-12-29 13:17'     # daqui em diante a hora já é gravada certa

# (tabela, coluna, condição extra)
COLUNAS = [(t, c, '') for t, cs in {
    'oc_pedidos': 'recebido_em separado_em', 'oc_itens': 'revisado_em sep_em', 'oc_distrib': 'sep_em',
    'oc_exclusoes': 'excluido_em', 'oc_referencia_info': 'atualizado_em', 'oc_historico': 'em', 'oc_sep_log': 'em',
    'oc_precos': 'em', 'oc_forn_extra': 'em', 'oc_envios': 'montado_em conferido_em', 'oc_envio_itens': 'resolvido_em',
    'oc_ajuste_geral': 'em', 'oc_fluxo': 'em', 'sg_rodadas': 'criada_em', 'sg_estado': 'atualizado_em', 'sg_cancel': 'em',
    'consumo_interno': 'em', 'ep_lancamentos': 'criado_em confirmado_fin_em', 'fluxo_saidas': 'criado_em',
    'fin_log': 'em', 'fin_usuarios': 'criado_em', 'insumos': 'data_revisao_custo',
    'produtos': 'data_revisao data_revisao_custo'}.items() for c in cs.split()]
# 210 custos lançados de uma vez em 02/12 já estavam na hora certa
COLUNAS.append(('historico_custo_fichas', 'data_registro', "data_registro NOT LIKE '2026-12-02 14:07%'"))

# Gravados em UTC no próprio dia 29/12 com hora maior que 13:17: (tabela, coluna, rowid, valor), tirados do backup
# feito logo antes da publicação. Sem a lista não dá para separá-los do que foi gravado certo naquela tarde.
DIA_29 = {
    ('oc_pedidos', 'recebido_em', 24, '2026-12-29 15:35'),
    ('oc_itens', 'revisado_em', 159, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 160, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 162, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 166, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 167, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 168, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 169, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 170, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 171, '2026-12-29 15:22'),
    ('oc_itens', 'revisado_em', 172, '2026-12-29 15:22'),
    ('oc_itens', 'sep_em', 175, '2026-12-29 16:00'),
    ('oc_distrib', 'sep_em', 484, '2026-12-29 15:15'),
    ('oc_historico', 'em', 20, '2026-12-29 15:35'),
    ('oc_sep_log', 'em', 157, '2026-12-29 15:15'),
    ('oc_envios', 'montado_em', 6, '2026-12-29 15:15'),
    ('oc_fluxo', 'em', 29, '2026-12-29 15:15'),
}


def corrigir(db, backup):
    db.execute('CREATE TABLE IF NOT EXISTS oc_config (chave TEXT PRIMARY KEY, valor TEXT)')
    if db.execute("SELECT 1 FROM oc_config WHERE chave='hora_corrigida'").fetchone():
        return 0
    backup('antes_hora')
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    if db.execute("SELECT 1 FROM oc_config WHERE chave='hora_corrigida'").fetchone():
        db.rollback(); return 0
    db.execute('CREATE TABLE IF NOT EXISTS hora_corrigida (tabela TEXT, coluna TEXT, linha INTEGER, antes TEXT, depois TEXT)')
    existe = {t[0]: {r[1] for r in db.execute(f'PRAGMA table_info("{t[0]}")').fetchall()}
              for t in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    n = 0

    def menos3(tab, col, linhas):
        nonlocal n
        for rid, v in linhas:
            fmt = '%Y-%m-%d %H:%M:%S' if len(v) == 19 else '%Y-%m-%d %H:%M'
            try:
                novo = (datetime.strptime(v, fmt) - timedelta(hours=3)).strftime(fmt)
            except ValueError:
                continue                       # só data, sem hora: fica como está
            db.execute(f'UPDATE "{tab}" SET "{col}"=? WHERE rowid=?', (novo, rid))
            db.execute('INSERT INTO hora_corrigida VALUES (?,?,?,?,?)', (tab, col, rid, v, novo))
            n += 1

    for tab, col, cond in COLUNAS:
        if col not in existe.get(tab, ()):
            continue
        ls = db.execute(f'SELECT rowid, "{col}" FROM "{tab}" WHERE LENGTH("{col}")>=16 AND "{col}">=?'
                        + (f' AND {cond}' if cond else ''), (SERVIDOR,)).fetchall()
        menos3(tab, col, [(r, v) for r, v in ls if v < PUBLICADO or (tab, col, r, v) in DIA_29])
    # o padrão desta coluna é sempre UTC (até esta correção); os de 09:00:00 são os preços de partida, sem hora real
    if 'historico_precos' in existe:
        menos3('historico_precos', 'data_registro', db.execute(
            "SELECT rowid, data_registro FROM historico_precos WHERE LENGTH(data_registro)=19 AND data_registro NOT LIKE '%09:00:00'").fetchall())
    db.execute("INSERT INTO oc_config (chave, valor) VALUES ('hora_corrigida', ?)", (f'{datetime.now():%Y-%m-%d %H:%M} · {n} registros',))
    db.commit()
    return n
