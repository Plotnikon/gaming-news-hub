import json, sys, collections
sys.argv=['x','--dry']
import collect
rows=[json.loads(l) for l in open('inbox.jsonl') if l.strip()]
seen=collections.OrderedDict()
for r in reversed(rows):
    if any(d in r['link'].lower() for d in collect.SKIP_TEXT_DOMAINS): continue
    seen.setdefault(r['src'], r)
res=[]
for src,r in seen.items():
    t=collect.fetch_text(r['link'])
    res.append({'src':src,'link':r['link'],'len':len(t),'head':t[:120].replace('\n',' ')})
json.dump(res,open('probe.json','w'),ensure_ascii=False,indent=1)
