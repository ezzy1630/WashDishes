"""Build private offline review packets and compare independent and suggestion-assisted answers.

The input is JSON with "residents" (names), "reviewers" (distinct aliases), and "cases".
Each held-out case has an id, images (local JPEG/PNG files), truth (a resident or null)
and suggestion (a resident). Truth is only used by score. Each reviewer sees each case
once. Keep packets local; they contain kitchen images. Neither command opens a database.
"""
from __future__ import annotations

import argparse
import base64
import json
import random
import statistics
from pathlib import Path


def assignments(study, seed):
    residents, reviewers, cases = (study[k] for k in ('residents', 'reviewers', 'cases'))
    if (not residents or len(set(residents)) != len(residents) or not all(isinstance(x, str) and x for x in residents)
            or len(set(reviewers)) != len(reviewers) or len(reviewers) < 2 or not all(isinstance(x, str) and x for x in reviewers)):
        raise ValueError('Supply named residents and at least two distinct reviewer aliases.')
    if (not cases or len({case['id'] for case in cases}) != len(cases)
            or any(not isinstance(c['id'], str) or not c['id'] or c['suggestion'] not in residents
                   or c['truth'] not in [None, *residents] or not c['images'] for c in cases)):
        raise ValueError('Cases need distinct IDs, local images, a known suggestion and independent truth.')
    rng = random.Random(seed)
    people, order = rng.sample(reviewers, len(reviewers)), rng.sample(cases, len(cases))
    return {r: {c['id']: ('assisted' if (i + j) % 2 else 'independent') for j, c in enumerate(order)}
            for i, r in enumerate(people)}


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Dish use review</title><style>body{font:18px system-ui;max-width:48rem;margin:auto;padding:1rem}
img{max-width:100%;max-height:48vh}button{padding:.65rem;margin:.25rem}figure{margin:1rem 0}</style>
<main><h1>Dish use review</h1><p>Identify the person who used this dish. Choose “Can’t tell” if the
footage only shows someone moving it, or if the user is unclear.</p>
<section id=case></section></main><script>
const packet=PACKET, panel=document.querySelector('#case'), responses=[];
function button(text, fn){const b=document.createElement('button');b.textContent=text;b.onclick=fn;panel.append(b)}
function next(){
  panel.replaceChildren();
  const c=packet.cases[responses.length];
  if(!c){button('Save answers',()=>{const a=document.createElement('a');
    const url=URL.createObjectURL(new Blob([JSON.stringify({reviewer:packet.reviewer,responses})],{type:'application/json'}));
    a.href=url;a.download='dish-review-answers.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)});return}
  const heading=document.createElement('h2');heading.textContent='Dish '+(responses.length+1)+' of '+packet.cases.length;panel.append(heading);
  const pictures=c.images.map((src,i)=>{const img=document.createElement('img');img.src=src;img.alt='Evidence frame '+(i+1);panel.append(img);return img});
  Promise.all(pictures.map(x=>x.decode())).then(()=>{
    if(c.suggestion){const p=document.createElement('p');p.textContent='Camera suggestion: '+c.suggestion;panel.append(p)}
    const start=performance.now();
    for(const name of [...packet.residents,null])button(name??'Can’t tell',()=>{
      responses.push({id:c.id,arm:c.suggestion?'assisted':'independent',answer:name,seconds:(performance.now()-start)/1000});next()});
  }).catch(()=>{const p=document.createElement('p');p.textContent='An evidence image could not be opened.';panel.append(p)});
}button('Start review',next);
</script>"""


def packets(study, seed, base, destination):
    arms = assignments(study, seed)
    out = []
    for case in study['cases']:
        images = []
        for name in case['images']:
            raw = (base / name).read_bytes()
            mime = 'jpeg' if raw.startswith(b'\xff\xd8\xff') else 'png' if raw.startswith(b'\x89PNG\r\n\x1a\n') else None
            if not mime:
                raise ValueError(f'Expected a JPEG or PNG for {name}')
            images.append(f'data:image/{mime};base64,' + base64.b64encode(raw).decode())
        out.append(dict(id=case['id'], suggestion=case['suggestion'], images=images))
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for i, (reviewer, choices) in enumerate(arms.items(), 1):
        cases = [{**c, 'suggestion': c['suggestion'] if choices[c['id']] == 'assisted' else None} for c in out]
        random.Random(f'{seed}:{reviewer}').shuffle(cases)
        payload = json.dumps(dict(reviewer=reviewer, residents=study['residents'], cases=cases)).replace('<', r'\u003c')
        target = destination / f'reviewer-{i}.html'
        target.write_text(PAGE.replace('PACKET', payload))
        target.chmod(0o600)
        print(f'{reviewer}: {target}')


def score(study, seed, submissions):
    arms = assignments(study, seed)
    truth = {c['id']: c['truth'] for c in study['cases']}
    rows = {cid: {'independent': [], 'assisted': []} for cid in truth}
    seen = set()
    for submission in submissions:
        who = submission['reviewer']
        for response in submission['responses']:
            cid, answer, seconds = (response[k] for k in ('id', 'answer', 'seconds'))
            if ((who, cid) in seen or who not in arms or cid not in truth or answer not in [None, *study['residents']]
                    or response.get('arm') != arms[who][cid]
                    or not isinstance(seconds, (int, float)) or not 0 <= seconds < float('inf')):
                raise ValueError('Duplicate or invalid review response.')
            seen.add((who, cid))
            rows[cid][arms[who][cid]].append(dict(correct=answer == truth[cid], abstained=answer is None, seconds=seconds))
    both = [row for row in rows.values() if all(row.values())]
    result = {'cases': len(rows), 'responses': len(seen), 'paired_cases': len(both)}
    for arm in ('independent', 'assisted'):
        result[arm] = {key: statistics.mean(statistics.mean(f(r) for r in row[arm]) for row in both) if both else None
                       for key, f in [('accuracy', lambda r: r['correct']), ('abstention', lambda r: r['abstained']),
                                      ('answered_under_one_minute', lambda r: r['seconds'] < 60)]}
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seed', type=int, default=1, help='Use the same seed to build packets and score answers.')
    parser.add_argument('study', type=Path)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('packets').add_argument('destination', type=Path)
    actions.add_parser('score').add_argument('submissions', type=Path, nargs='*')
    args = parser.parse_args()
    study = json.loads(args.study.read_text())
    if args.action == 'packets':
        packets(study, args.seed, args.study.parent, args.destination)
    else:
        print(json.dumps(score(study, args.seed, [json.loads(p.read_text()) for p in args.submissions]), indent=2))
