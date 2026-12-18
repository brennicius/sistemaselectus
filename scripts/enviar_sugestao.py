"""Envia a aba P75 do Consolidado para a tela "Sugestão de Compras" do sistema (rodada nova).
Uso: python enviar_sugestao.py [--url https://...] [--arquivo caminho.xlsx] [--sem-enviar]
O Consolidado é gravado pelo openpyxl, sem valores calculados nas fórmulas: por isso uma CÓPIA é recalculada no Excel
(o original não é tocado)."""
import json, os, re, shutil, subprocess, sys, tempfile, unicodedata, urllib.request
from datetime import datetime
import openpyxl

CONS = r'C:\Users\Selectus\Desktop\Analise Claude\Vendas diarias\Consolidado\Consolidado por PDV.xlsx'
BEEPAY = r'C:\Users\Selectus\Desktop\Beepay Automacao'
URL = 'https://web-production-0b972.up.railway.app'
ABA = 'Sugestao por Pico P75'
COD = {'H.Port': 'H. Portugues', 'S.Amaro': 'Santo Amaro', 'Izabel': 'Izabel', 'Amaro2': 'Amaro2'}   # PDVs com Compra 1


def norm(t):
    t = unicodedata.normalize('NFD', str(t))
    t = ''.join(c for c in t if unicodedata.category(c) != 'Mn').upper().strip().strip('"\'')
    t = re.sub(r'\s+', ' ', t)
    t = re.sub(r'\s+\d+[,\.]\d*\s*$', '', t)
    t = re.sub(r'(\s*-\s*\d+\s*(?:G|ML|KG|L))\s*-\s*\d+\s*(?:G|ML|KG|L)\s*$', r'\1', t, flags=re.I)
    t = re.sub(r'(\d+\s*(?:G|ML|KG|L))\s*-\s*\d+\s*(?:G|ML|KG|L)\s*$', r'\1', t, flags=re.I)
    return t.strip()


def recalcular(origem, destino):
    ps = ('$x=New-Object -ComObject Excel.Application;$x.Visible=$false;$x.DisplayAlerts=$false\n'
          'try{$wb=$x.Workbooks.Open("%s");$x.CalculateFull()\n'
          'foreach($n in @($wb.Worksheets|%%{$_.Name})){if($n -ne "%s"){$wb.Worksheets.Item($n).Delete()}}\n'
          '$wb.SaveAs("%s",51);$wb.Close($false)}finally{$x.Quit()}\n') % (origem, ABA, destino)
    arq = os.path.join(tempfile.gettempdir(), 'recalc_p75.ps1')
    open(arq, 'wb').write(b'\xef\xbb\xbf' + ps.encode('utf-8'))
    subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', arq], check=True, timeout=600)


def main():
    url = URL
    arquivo = CONS
    if '--url' in sys.argv:
        url = sys.argv[sys.argv.index('--url') + 1].rstrip('/')
    if '--arquivo' in sys.argv:
        arquivo = sys.argv[sys.argv.index('--arquivo') + 1]
    sys.path.insert(0, BEEPAY)
    from reposicao_meio import REPOSICAO_MEIO
    rep = {cod: {norm(k): v for k, v in REPOSICAO_MEIO.get(nome, {}).items()} for cod, nome in COD.items()}
    pasta = tempfile.mkdtemp()
    cop, calc = os.path.join(pasta, 'cons.xlsx'), os.path.join(pasta, 'calc.xlsx')
    shutil.copy2(arquivo, cop)
    quando = datetime.fromtimestamp(os.path.getmtime(arquivo))
    recalcular(cop, calc)
    ws = openpyxl.load_workbook(calc, data_only=True)[ABA]
    wf = openpyxl.load_workbook(cop)[ABA]          # cores (cinza = fora do planograma)
    rows = list(ws.iter_rows(values_only=True))
    cab = rows[2]
    prim = {}
    for i, n in enumerate(cab):
        if n and n not in prim:
            prim[n] = i
    comprar = {n[len('Comprar '):]: i for i, n in enumerate(cab) if n and str(n).startswith('Comprar ')}
    nomes = {'H.Port': 'H.Port', 'S.Amaro': 'S.Amaro', 'Izabel': 'Izabel', 'Amaro2': 'Amaro2', 'Agnus': 'Agnus',
             'Aeroporto': 'Aeroporto', 'Hosp. Bahia': 'Hosp. Bahia', 'Bahia Concierge': 'Bahia Concierge'}
    linhas, cat = [], ''
    for r, row in enumerate(rows[3:], start=4):
        a, b = row[0], row[1]
        if not b or not a or str(a).startswith('  '):
            continue
        n = lambda nome: float(row[prim[nome]] or 0)
        prod = norm(b)
        dest = {}
        for cod in nomes:
            ci = comprar[cod]
            v = float(row[ci] or 0)
            cinza = (wf.cell(r, ci + 1).fill.fgColor.rgb or '').endswith('BFBFBF') and wf.cell(r, ci + 1).fill.fill_type
            c1 = min(v, rep[cod].get(prod, 0)) if cod in rep else 0.0
            dest[cod] = {'c1': c1, 'c2': v - c1, 'fora': bool(cinza)}
        c1t, c2t = n('Compra 1 (quinta)'), n('Compra 2 (próx. seg)')
        if c1t <= 0 and c2t <= 0 and not any(d['c1'] or d['c2'] for d in dest.values()):
            continue
        linhas.append({'categoria': str(a), 'produto': str(b), 'fornecedor': row[prim['Fornecedor']] or '', 'qtd_min': row[prim['Qtd Mín.']],
                       'preco': row[prim['Custo Unit.']], 'est_central': n('Est. Central'), 'desejado': n('Estoque Central desejado'),
                       'c1_total': c1t, 'c2_total': c2t, 'dest': dest})
    print(f'{len(linhas)} produtos com compra | Compra 1 R$ {sum(l["c1_total"] * (l["preco"] or 0) for l in linhas):,.2f} | '
          f'Compra 2 R$ {sum(l["c2_total"] * (l["preco"] or 0) for l in linhas):,.2f}')
    if '--sem-enviar' in sys.argv:
        json.dump(linhas, open(os.path.join(pasta, 'payload.json'), 'w', encoding='utf-8'), ensure_ascii=False)
        print('payload em', pasta); return
    req = urllib.request.Request(url + '/sugestao-compras/importar', method='POST', headers={'Content-Type': 'application/json'},
                                 data=json.dumps({'fonte': f'P75 de {quando:%d/%m %H:%M}', 'linhas': linhas}).encode('utf-8'))
    print(urllib.request.urlopen(req, timeout=120).read().decode())
    shutil.rmtree(pasta, ignore_errors=True)


if __name__ == '__main__':
    main()
