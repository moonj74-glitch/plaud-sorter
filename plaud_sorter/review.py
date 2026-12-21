"""Opt-in offline intake. No background service or remote connection."""
import argparse
import json
from html import escape as esc
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .intake import AUDIO, Intake
from .sorter import Settings, _norm
from .util import load_toml, load_books

STYLE = """
*{box-sizing:border-box}body{margin:0 auto;max-width:760px;padding:24px 16px 60px;
color:#132f39;background:#eff4f3;font:17px/1.5 system-ui}h1,h2,h3{line-height:1.19;margin:12px 0}
h1{font-size:34px;letter-spacing:-1px}small{color:#476173}article,form{padding:18px;border-radius:14px;
background:white;margin:18px 0;overflow-wrap:anywhere}article form{padding:0}select,input,button{
display:block;width:100%;font:inherit;border:1px solid #80989a;border-radius:8px;padding:11px;
margin:5px 0 14px;background:white;color:inherit}button{color:white;background:#086354;font-weight:600}
:focus-visible{outline:3px solid #ca6100;outline-offset:3px}b{color:#096252}.error{color:#812c1e}
.status{border-left:5px solid #087560;padding:12px;background:#fff}summary{cursor:pointer;padding:8px 0}
"""


def intake_catalog(s: Settings, books: list[dict]) -> list[dict]:
    """Give each book a folder. A folder written in books.toml wins. Otherwise
    look in book_roots for a subfolder named with the book's code or title."""
    subdirs = []
    for root in s.book_roots:
        if root.exists():
            subdirs += [d for d in root.iterdir() if d.is_dir()]
    out = []
    for b in books:
        b = dict(b)
        if b.get("folder"):
            b["folder"] = str(s.p(b["folder"]))
        else:
            code = b["code"].lower()
            names = [_norm(n) for n in [b["title"].split("(")[0], *b.get("aliases", [])] if _norm(n)]
            matches = []
            for d in subdirs:
                name = _norm(d.name)
                if code in name.split() or any(name == n or name.startswith(n + " ") for n in names):
                    matches.append(d)
            if len(matches) == 1:
                b["folder"] = str(matches[0])
        out.append(b)
    return out


def page(queue, message=''):
    choices = queue.choices()
    rows = queue.rows()
    def options(audio):
        return ''.join(f'<option value="{esc(key)}">{esc(key)}</option>' for key, src in choices.items()
                       if (src.suffix.lower() in AUDIO) == audio)
    result = ['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">',
              '<title>Recording inbox</title><style>', STYLE, '</style><main><small>PLAUD SORTER &nbsp; / &nbsp; LOCAL REVIEW</small>',
              '<h1>Recording inbox</h1><p>Choose a recording, a transcript or both. Originals stay in the export folder.</p>',
              f'<p role="status" class="status">{esc(message)}</p>' if message else '',
              '<form method="post"><label>Recording<select name="audio"><option value="">No recording</option>',
              options(True), '</select></label><label>Transcript<select name="text"><option value="">No transcript</option>',
              options(False), '</select></label><label>Title (optional)<input maxlength="200" name="title"></label>',
              '<button name="action" value="review">Check files and suggest a project</button>',
              '<a href="/">Refresh exports</a></form>',
              f'<h2>Review queue · {sum(r["state"]!="filed" for r in rows)} open</h2>']
    if not rows:
        result.append('<p>Nothing to review yet.</p>')
    for row in rows:
        info, items = json.loads(row['info']), json.loads(row['items'])
        title = info['title'] or next(iter(items.values()))['name']
        status = {'filed':'Filed', 'review':'Needs review', 'copying':'Interrupted · resume', 'retry':'Retry needed'}[row['state']]
        result.append(f'<article><b>{status}</b><h3>{esc(title)}</h3>')
        result.extend(f'<div>{esc(x["name"])} · {x["size"]:,} bytes</div>' for x in items.values())
        if row['error']:
            result.append(f'<p role="alert" class="error">{esc(row["error"])}</p>')
        if row['state'] == 'filed':
            result.append(f'<p>{esc(row["project"])} · {esc(row["folder"])}</p>')
            result.append(f'RCC #{row["recording"]}' if row['recording'] else 'Transcript only · no audio record created')
        else:
            suggestion = info['proposal'] or ('Multiple possible projects' if info['evidence'] else 'No clear match')
            result.append(f'<p>Suggested project · <b>{esc(suggestion)}</b></p>')
            for code, terms in info['evidence'].items():
                result.append(f'<div>{esc(code)} — {esc(", ".join(terms))}</div>')
            result.append(f'<form method="post"><input type="hidden" name="id" value="{row["id"]}"><label>Confirm destination<select name="code" required><option value="">Choose a project</option>')
            for code, project in queue.catalog.items():
                if row['project'] and row['project'] != code:
                    continue
                folder = project.get('folder')
                flags = ' disabled' if not folder else ' selected' if code == (row['project'] or info['proposal']) else ''
                result.append(f'<option value="{esc(code)}"{flags}>{esc(code)} · {esc(project["title"])} · {esc(str(folder or "set one unique folder in the catalog"))}</option>')
            label = 'Retry verified copies' if row['project'] else 'Confirm and file copies'
            result.append(f'</select></label><button name="action" value="file">{label}</button></form>')
        result.append('</article>')
    return ''.join(result) + '</main></html>'


def serve(queue, port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.render(False)

        def do_POST(self):
            self.render(True)

        def render(self, post):
            host = '127.0.0.1:' + str(self.server.server_port)
            if self.path != '/' or self.headers.get('Host') != host:
                return self.send_error(404)
            if post and (self.headers.get('Origin') != 'http://' + host or
                         self.headers.get_content_type() != 'application/x-www-form-urlencoded'):
                return self.send_error(403)
            message = ''
            if post:
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length <= 8192:
                        return self.send_error(413)
                    data = parse_qs(self.rfile.read(length).decode(), max_num_fields=8)
                    if data.get('action') == ['review']:
                        _, fresh = queue.stage(data.get('audio', []) + data.get('text', []),
                                               {'title': data.get('title', [''])[0]})
                        message = 'Ready to review.' if fresh else 'Already in your queue. No duplicate created.'
                    elif data.get('action') == ['file']:
                        queue.route(data['id'][0], data['code'][0])
                        message = 'Copies verified and filed.'
                    else:
                        return self.send_error(400)
                except Exception as exc:
                    message = 'Could not finish. ' + str(exc)
            body = page(queue, message).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return HTTPServer(('127.0.0.1', port), Handler)


def main():
    parser = argparse.ArgumentParser(description='Review selected exports on this computer only')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--db', type=Path, required=True, help='Separate RCC import profile')
    args = parser.parse_args()
    settings = Settings(load_toml(args.config), args.config.resolve().parent)
    books = intake_catalog(settings, load_books(settings.books_file))
    with serve(Intake(settings, books, args.db)) as server:
        print(f'Open http://127.0.0.1:{server.server_port}/ on this computer. Ctrl+C to close.', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
