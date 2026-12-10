"""Senha de entrada do sistema.

A senha fica na variavel de ambiente SENHA_SISTEMA (configurada no Railway), nunca no codigo.
Sem a variavel, o sistema abre normalmente, sem pedir senha.
"""
import hashlib
import hmac
import os
import time
from datetime import timedelta

from flask import jsonify, redirect, render_template, request, session, url_for

MAX_ERROS = 8
JANELA_SEG = 300
_erros = {}


def _senha():
    return (os.environ.get('SENHA_SISTEMA') or '').strip()


def _marca(senha):
    # muda quando a senha muda, o que desconecta todo mundo
    return hashlib.sha256(('selectus-acesso:' + senha).encode()).hexdigest()


def _destino_seguro(caminho):
    if caminho and caminho.startswith('/') and not caminho.startswith('//') and '\\' not in caminho:
        return caminho
    return '/'


def init_app(app):
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    if _senha():
        # a chave que assina o login nao pode ser a que esta no codigo
        app.secret_key = hashlib.sha256(('selectus-sessao:' + _senha()).encode()).hexdigest()

    @app.context_processor
    def _contexto():
        return {'senha_ativa': bool(_senha())}

    @app.before_request
    def _exigir_senha():
        senha = _senha()
        if not senha or request.endpoint in ('entrar', 'static'):
            return None
        if session.get('acesso') == _marca(senha):
            return None
        if request.method != 'GET' or request.is_json:
            return jsonify({'ok': False, 'erro': 'Entre no sistema com a senha.'}), 401
        return redirect(url_for('entrar', ir=request.path))

    @app.route('/entrar', methods=['GET', 'POST'])
    def entrar():
        senha = _senha()
        destino = _destino_seguro(request.values.get('ir'))
        if not senha:
            return redirect(destino)
        erro = None
        if request.method == 'POST':
            ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[-1].strip()
            agora = time.time()
            recentes = [t for t in _erros.get(ip, []) if agora - t < JANELA_SEG]
            if len(recentes) >= MAX_ERROS:
                erro = 'Muitas tentativas. Espere 5 minutos.'
            elif hmac.compare_digest(request.form.get('senha', '').strip().encode(), senha.encode()):
                _erros.pop(ip, None)
                session.permanent = True
                session['acesso'] = _marca(senha)
                return redirect(destino)
            else:
                _erros[ip] = recentes + [agora]
                erro = 'Senha incorreta.'
        return render_template('entrar.html', erro=erro, ir=destino)

    @app.route('/sair')
    def sair():
        session.clear()
        return redirect(url_for('entrar'))
