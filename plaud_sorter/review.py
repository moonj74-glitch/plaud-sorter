"""Opt-in offline intake. No background service or remote connection."""
import argparse
import json
from html import escape as esc
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .intake import AUDIO, MAX_LISTED, Intake, plain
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
.status{border-left:5px solid #087560;padding:12px;background:#fff}summary{cursor:pointer;padding:12px 0;min-height:44px}
select,input,button{min-height:48px}.quiet{background:white;color:#0b4f45;border-color:#0b6f5e}.tally{display:flex;flex-wrap:wrap;gap:8px;padding:0;list-style:none}
.tally li{background:white;border-radius:10px;padding:8px 14px}.tally b{font-size:22px;margin-right:6px}.why{color:#3d5662;font-size:15px}
@media (prefers-color-scheme:dark){body{background:#101b1e;color:#e6efee}article,form,.status,.tally li,select,input{background:#18272b;color:#e6efee}
small,.why{color:#a9bdc2}b{color:#7fd6bd}.error{color:#ffb3a3}.quiet{background:#18272b;color:#9fe3cf}a{color:#9fe3cf}article form{background:none}}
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


STATES = {'review': 'Needs your choice', 'retry': 'Did not finish', 'copying': 'Interrupted', 'filed': 'Filed', 'left': 'Left unfiled'}
SHOWN_DONE = 30


def why(info):
    """The reasons for a suggestion, in plain words."""
    past = info.get('earlier')
    if past:
        yield (f'The sorter read this transcript before and chose {past["code"]} ({past["confidence"]:.0%} sure).'
               + (f' {past["reason"]}' if past['reason'] else ''))
        if past['dest']:
            yield f'The sorter already copied the transcript to {past["dest"]}.'
    for code, terms in info['evidence'].items():
        yield f'{code}: the file mentions {", ".join(terms)}.'


def picker(queue, row, chosen, label, action):
    out = [f'<form method="post"><input type="hidden" name="id" value="{row["id"]}"><label>Project<select name="code" required><option value="">Choose a project</option>']
    for code, project in sorted(queue.catalog.items(), key=lambda x: x[1]['title'].casefold()):
        folder = project.get('folder')
        flags = ' disabled' if not folder else ' selected' if code == chosen else ''
        out.append(f'<option value="{esc(code)}"{flags}>{esc(project["title"])} · {esc(code)}{"" if folder else " (no folder set)"}</option>')
    out.append(f'</select></label><button name="action" value="{action}">{esc(label)}</button></form>')
    return ''.join(out)


def one(queue, row, action, label):
    return (f'<form method="post"><input type="hidden" name="id" value="{row["id"]}">'
            f'<button class="quiet" name="action" value="{action}">{esc(label)}</button></form>')


def card(queue, row):
    info, items = json.loads(row['info']), json.loads(row['items'])
    title = info['title'] or Path(next(iter(items.values()))['name']).stem
    out = [f'<article><b>{STATES[row["state"]]}</b><h3>{esc(title)}</h3>']
    out += [f'<div>{"Recording" if k == "audio" else "Transcript"}: {esc(x["name"])}</div>' for k, x in items.items()]
    if row['error']:
        out.append(f'<p role="alert" class="error">{esc(row["error"])}</p>')
    if row['state'] == 'filed':
        out.append(f'<p>In {esc(queue.catalog.get(row["project"], {}).get("title", row["project"]))}: {esc(row["folder"])}</p>')
        if info.get('kept_both'):  # PS-5
            out.append('<p class="why">Two transcripts are kept: the library has its first one, and this one is in the folder above.</p>')
        for other in info.get('also_in', []):
            out.append(f'<p class="why">Earlier copies are still in {esc(other)}. This program never deletes files.</p>')
        out.append(f'<p class="why">{"Recording Command Center #" + str(row["recording"]) if row["recording"] else "Transcript only. No recording was added to the library."}</p>')
        out.append('<details><summary>Wrong project?</summary>' + picker(queue, row, '', 'Copy it to this project instead', 'refile') + '</details>')
    elif row['state'] == 'left':
        out.append('<p>Nothing was copied.</p>' + one(queue, row, 'reopen', 'Bring it back'))
    elif row['project'] and row['project'] not in queue.catalog:
        out.append(f'<p>Some copies are already in {esc(row["folder"] or row["project"])}, but {esc(row["project"])} is no longer in your project list. '
                   'Nothing was lost. To finish, put it back in books.toml, then close this program and open it again.</p>')
    elif row['project'] and row['state'] == 'retry' and 'already has another transcript' in (row['error'] or ''):
        # PS-5: retrying can never finish this one, so offer the way out instead of a loop
        out.append(f'<p>The library already has a different transcript for this recording. Both copies are kept: the library keeps its first one, '
                   f'and this one is in {esc(row["folder"] or row["project"])}.</p>' + one(queue, row, 'keepboth', 'Keep both and stop asking'))
    elif row['project']:
        out.append(f'<p>Some copies are already in {esc(queue.catalog.get(row["project"], {}).get("title", row["project"]))}. Retrying finishes the rest and never makes a second copy.</p>')
        out.append(f'<form method="post"><input type="hidden" name="id" value="{row["id"]}"><input type="hidden" name="code" value="{esc(row["project"])}"><button name="action" value="file">Finish filing</button></form>')
    else:
        found = info['proposal']
        if found and found not in queue.catalog:
            out.append(f'<p class="error">The project suggested earlier ({esc(found)}) is no longer in your project list. Choose another project, or leave this unfiled. '
                       'If it was taken out by mistake, put it back in books.toml, then close this program and open it again.</p>')
        elif found:
            out.append(f'<p>{"Suggested" if info.get("clear") else "Possible, please check"}: <b>{esc(queue.catalog[found]["title"])}</b></p>')
            if not queue.catalog[found].get('folder'):
                out.append('<p class="error">That project has no folder set yet, so it cannot be filed there.</p>')
        else:
            out.append('<p>' + ('More than one project fits. Please choose.' if info['evidence'] or info.get('earlier') else 'No project was mentioned. Please choose, or leave it unfiled.') + '</p>')
        out += [f'<p class="why">{esc(w)}</p>' for w in why(info)]
        out.append(picker(queue, row, found, 'File here', 'file') + one(queue, row, 'leave', 'Leave it unfiled'))
    return ''.join(out) + '</article>'


def page(queue, message='', problems=()):
    choices = queue.choices()
    rows = queue.rows()
    by = {k: [r for r in rows if r['state'] == k] for k in STATES}
    unfinished = by['retry'] + by['copying']
    clear = sum(1 for r in by['review'] if (i := json.loads(r['info'])).get('clear') and queue.catalog.get(i['proposal'], {}).get('folder'))
    def options(audio):
        return ''.join(f'<option value="{esc(key)}">{esc(key.split("/", 1)[1])}</option>' for key, src in choices.items()
                       if (src.suffix.lower() in AUDIO) == audio)
    out = ['<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">',
           '<title>Recording inbox</title><style>', STYLE, '</style></head><body><main><small>PLAUD SORTER &nbsp; / &nbsp; ON THIS COMPUTER ONLY</small>',
           '<h1>Recording inbox</h1><p>Your exports stay where they are. This makes checked copies in your project folders.</p>',
           f'<p role="status" class="status">{esc(message)}</p>' if message else '']
    if problems:
        out.append('<article role="alert"><h3>These need a look</h3>' + ''.join(f'<p class="error">{esc(n)}: {esc(t)}</p>' for n, t in problems) + '</article>')
    if getattr(queue, 'more', False):  # PS-7: never stop at the limit without saying so
        out.append(f'<p role="alert" class="error">The export folder holds more than {MAX_LISTED:,} recordings and transcripts. '
                   f'Only the first {MAX_LISTED:,} are shown and brought in. Move finished exports to another folder to see the rest.</p>')
    if not any(root.is_dir() for root in queue.settings.inbox):
        out.append('<p role="alert" class="error">The export folder was not found: ' + esc(', '.join(map(str, queue.settings.inbox))) + '</p>')
    out.append('<ul class="tally">' + ''.join(f'<li><b>{n}</b>{t}</li>' for n, t in
               [(len(by['review']), 'need a choice'), (len(unfinished), 'did not finish'), (len(by['filed']), 'filed'), (len(by['left']), 'left unfiled')]) + '</ul>')
    out.append(f'<form method="post"><button name="action" value="import">Bring in all new exports</button><span class="why">{len(choices)} files in the export folder. A recording and transcript with the same name stay together.</span></form>')
    if clear:
        out.append(f'<form method="post"><button name="action" value="clear">File the {clear} clear {"match" if clear == 1 else "matches"}</button><span class="why">Only items marked Suggested. Everything else waits for you.</span></form>')
    for heading, group in [('Did not finish', unfinished), ('Needs your choice', by['review'])]:
        if group:
            out.append(f'<h2>{heading} · {len(group)}</h2>' + ''.join(card(queue, r) for r in group))
    if not unfinished and not by['review']:
        out.append('<p>Nothing is waiting for you.</p>')
    out.append('<details><summary>Pair two files by hand</summary><form method="post"><label>Recording<select name="audio"><option value="">No recording</option>'
               + options(True) + '</select></label><label>Transcript<select name="text"><option value="">No transcript</option>' + options(False)
               + '</select></label><label>Title (optional)<input maxlength="200" name="title"></label><button name="action" value="review">Check these files</button></form></details>')
    done = by['filed'] + by['left']
    if done:
        out.append(f'<details><summary>Finished · {len(done)}</summary>' + ''.join(card(queue, r) for r in done[:SHOWN_DONE])
                   + (f'<p>Showing the latest {SHOWN_DONE}.</p>' if len(done) > SHOWN_DONE else '') + '</details>')
    return ''.join(out) + '</main></body></html>'


def serve(queue, port=0):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5  # PS-8 (Round 5): an idle connection used to freeze the page for everyone until it closed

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
            message, problems = '', []
            if post:
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length <= 8192:
                        return self.send_error(413)
                    data = parse_qs(self.rfile.read(length).decode(), max_num_fields=8)
                    action = data.get('action', [''])[0]
                    if action == 'import':
                        got = queue.import_all()
                        problems = got['problems']
                        message = (f'{got["new"]} new. {got["known"]} already here, so not repeated.'
                                   if got['new'] or got['known'] else 'No recordings or transcripts were found.')
                    elif action == 'clear':
                        done, problems = queue.route_clear()
                        message = f'{done} filed. Every copy was checked.'
                    elif action == 'refile':
                        queue.route(data['id'][0], data['code'][0], refile=True)
                        message = 'Copied to the project you chose. The earlier copies were left alone.'
                    elif action == 'leave':
                        message = 'Left unfiled. You can bring it back under Finished.' if queue.leave(data['id'][0]) else 'That item has changed. Look again below.'
                    elif action == 'keepboth':
                        message = ('Done. Both transcripts are kept.' if queue.keep_both(data['id'][0])
                                   else 'That item has changed. Look again below.')
                    elif action == 'reopen':
                        message = 'It is back in your list.' if queue.reopen(data['id'][0]) else 'That item has changed. Look again below.'
                    elif action == 'review':
                        _, fresh = queue.stage(data.get('audio', []) + data.get('text', []),
                                               {'title': data.get('title', [''])[0]})
                        message = 'Ready to review.' if fresh else 'Already in your queue. No duplicate created.'
                    elif action == 'file':
                        queue.route(data['id'][0], data['code'][0])
                        message = 'Copies verified and filed.'
                    else:
                        return self.send_error(400)
                except Exception as exc:
                    message = 'Could not finish. ' + (plain(exc) if not isinstance(exc, KeyError) else 'Choose a project first.')
            body = page(queue, message, problems).encode()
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
