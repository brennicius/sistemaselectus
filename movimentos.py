"""Histórico de entradas e saídas do estoque de insumos.

Gatilhos do banco registram toda mudança em estoque_atual / estoque_central,
venha de qualquer tela. A origem é preenchida pela rota que fez a mudança.
"""
import sqlite3
from datetime import date, timedelta

from flask import has_request_context, render_template, request

ORIGENS = {
    'insumo_estoque': 'Edição na tela',
    'insumo_estoque_central': 'Edição na tela',
    'insumo_editar': 'Cadastro do insumo',
    'insumo_ajustar_estoque': 'Ajuste de estoque',
    'insumo_ajuste_desfazer': 'Ajuste desfeito',
    'requisicao_nova': 'Requisição (Central → Cozinha)',
    'requisicao_fechar': 'Requisição fechada',
    'requisicao_cancelar': 'Requisição cancelada',
    'requisicao_excluir': 'Requisição excluída',
    'requisicao_consumo_add': 'Consumo de requisição',
    'requisicao_consumo_excluir': 'Consumo excluído',
    'nf_manual': 'Nota fiscal',
    'nf_confirmar': 'Nota fiscal',
    'consumo_interno': 'Baixa de estoque',
    'consumo_interno_excluir': 'Baixa de estoque desfeita',
}

_GATILHO = '''
CREATE TRIGGER IF NOT EXISTS trg_mov_{coluna}
AFTER UPDATE OF {coluna} ON insumos
WHEN ROUND(COALESCE(OLD.{coluna},0), 4) <> ROUND(COALESCE(NEW.{coluna},0), 4)
BEGIN
    INSERT INTO estoque_movimentos (insumo_id, data_hora, local, antes, depois)
    VALUES (NEW.id, datetime('now','-3 hours'), '{local}',
            COALESCE(OLD.{coluna},0), COALESCE(NEW.{coluna},0));
END
'''


def preparar(db):
    """Cria a tabela e os gatilhos. Pode rodar a cada subida do sistema."""
    nova = not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='estoque_movimentos'").fetchone()
    db.execute('''CREATE TABLE IF NOT EXISTS estoque_movimentos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        insumo_id INTEGER NOT NULL,
        data_hora TEXT NOT NULL,
        local TEXT NOT NULL,
        antes REAL,
        depois REAL,
        origem TEXT
    )''')
    if nova:
        # aproveita os ajustes que já estavam registrados (só têm a data)
        for local, coluna in (('Cozinha', 'cozinha'), ('Central', 'central')):
            db.execute(f'''
                INSERT INTO estoque_movimentos (insumo_id, data_hora, local, antes, depois, origem)
                SELECT insumo_id, data, ?, COALESCE(estoque_{coluna}_antes,0),
                       COALESCE(estoque_{coluna}_depois,0), 'Ajuste de estoque'
                FROM insumo_ajuste_log
                WHERE ROUND(COALESCE(estoque_{coluna}_antes,0),4)
                   <> ROUND(COALESCE(estoque_{coluna}_depois,0),4)
                ORDER BY id''', (local,))
    db.execute('CREATE INDEX IF NOT EXISTS ix_mov_data ON estoque_movimentos (data_hora)')
    db.execute(_GATILHO.format(coluna='estoque_atual', local='Cozinha'))
    db.execute(_GATILHO.format(coluna='estoque_central', local='Central'))
    db.commit()


def _origem_atual():
    if not has_request_context() or not request.endpoint:
        return 'Sistema'
    return ORIGENS.get(request.endpoint, request.endpoint.replace('_', ' ').capitalize())


def ligar_origem(conexao):
    """Faz os movimentos gravados por esta conexão receberem o nome da origem."""
    conexao.create_function('origem_atual', 0, _origem_atual)
    try:
        conexao.execute('''CREATE TEMP TRIGGER IF NOT EXISTS trg_mov_origem
            AFTER INSERT ON main.estoque_movimentos
            BEGIN
                UPDATE estoque_movimentos SET origem = origem_atual()
                WHERE id = NEW.id AND origem IS NULL;
            END''')
    except sqlite3.OperationalError:
        pass  # primeira subida: a tabela ainda não existe


def init_app(app, get_db):
    @app.route('/estoque/historico')
    def estoque_historico():
        hoje = date.today()
        f = {
            'de': request.args.get('de') or (hoje - timedelta(days=30)).isoformat(),
            'ate': request.args.get('ate') or '',
            'insumo': (request.args.get('insumo') or '').strip(),
            'local': request.args.get('local') or '',
            'tipo': request.args.get('tipo') or '',
        }
        onde, valores = ['m.data_hora >= ?'], [f['de']]
        if f['ate']:
            onde.append('substr(m.data_hora,1,10) <= ?')
            valores.append(f['ate'])
        if f['local']:
            onde.append('m.local = ?')
            valores.append(f['local'])
        if f['tipo'] == 'entrada':
            onde.append('m.depois > m.antes')
        elif f['tipo'] == 'saida':
            onde.append('m.depois < m.antes')

        db = get_db()
        nomes = [r['nome'] for r in db.execute('SELECT nome FROM insumos ORDER BY nome COLLATE NOCASE')]
        if f['insumo']:
            # nome exato mostra só aquele insumo; trecho do nome mostra todos que contêm
            if f['insumo'] in nomes:
                onde.append('i.nome = ?')
                valores.append(f['insumo'])
            else:
                onde.append('i.nome LIKE ?')
                valores.append(f"%{f['insumo']}%")
        limite = 1000
        linhas = db.execute(f'''
            SELECT m.*, i.nome, i.unidade_uso
            FROM estoque_movimentos m LEFT JOIN insumos i ON i.id = m.insumo_id
            WHERE {' AND '.join(onde)}
            ORDER BY substr(m.data_hora,1,10) DESC, m.id DESC
            LIMIT {limite + 1}''', valores).fetchall()
        db.close()

        cortado = len(linhas) > limite
        linhas = linhas[:limite]
        totais = None
        if linhas and len({r['insumo_id'] for r in linhas}) == 1 and not cortado:
            dif = [r['depois'] - r['antes'] for r in linhas]
            totais = {'entradas': sum(d for d in dif if d > 0),
                      'saidas': -sum(d for d in dif if d < 0),
                      'unidade': linhas[0]['unidade_uso']}
        return render_template('estoque_historico.html', linhas=linhas, f=f, nomes=nomes,
                               totais=totais, cortado=cortado, limite=limite)
