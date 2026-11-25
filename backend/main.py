"""
Ponto de entrada do backend.

A aplicação vive no pacote `app/` (ver app/__init__.py para a estrutura).
Este módulo apenas expõe `app` para o uvicorn, nos dois modos de execução:
  - a partir da raiz do projeto:  uvicorn backend.main:app   (systemd)
  - a partir de backend/:         uvicorn main:app
"""

if __package__:
    from .app.application import app
else:
    from app.application import app

__all__ = ["app"]
