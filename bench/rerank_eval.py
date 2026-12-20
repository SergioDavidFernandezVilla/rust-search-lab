"""Compare held-out relevance, local k6 latency and reranker-loss fallback."""
import argparse
import json
import os
import socket
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from run import ROOT, HERE, CORPUS, evaluate, query, ready, request, stop

CASES=json.loads((HERE/'heldout-rerank.json').read_text(encoding='utf8'))


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


def scoring(base, mode):
    rows=[]
    for case in CASES:
        result=query(base,case['q'],rank=mode,limit=5)
        if result['hits']:
            assert result['ranking']==mode, (mode,result['ranking'],case['q'])
        ids=[h['id'] for h in result['hits']]
        rows.append({'query':case['q'],'ids':ids,**evaluate(ids,case['grades'])})
    summary={key:statistics.mean(x[key] for x in rows) for key in ('ndcg5','recall5','reciprocal_rank5')}
    return rows,summary


def load(k6, url, mode):
    raw=subprocess.check_output([str(k6),'run','--quiet','--env','BASE_URL='+url,
                                 '--env','RANK='+mode,str(HERE/'rerank.js')],text=True,timeout=35)
    measures=json.loads(raw)['metrics']
    return {'requests':measures['http_reqs']['values']['count'],
            'rps':round(measures['http_reqs']['values']['rate'],2),
            'p95_ms':round(measures['http_req_duration']['values']['p(95)'],3),
            'fallback':measures['fallback_responses']['values']['count']}


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--python',required=True,type=Path)
    p.add_argument('--k6',required=True,type=Path)
    p.add_argument('--binary',type=Path,default=ROOT/'target/release'/('rust-search-lab.exe' if os.name=='nt' else 'rust-search-lab'))
    args=p.parse_args()
    rp,sp=port(),port()
    assert rp!=sp
    base,model_url=f'http://127.0.0.1:{sp}',f'http://127.0.0.1:{rp}'
    data={'queries':len(CASES),'vus':2,'duration_s_per_run':10}
    fillers=[{'id':f'catalog-{i:04}','title':f'Inventory entry {i}','category':'catalog',
              'body':f'Stock counts and warehouse bin assignments for tray {i}.'}
             for i in range(5000-len(CORPUS))]
    documents=CORPUS+fillers
    data['documents']=len(documents)
    model=rust=None
    with tempfile.TemporaryDirectory(prefix='rerank-lab-',dir=ROOT/'target') as directory:
        try:
            model=subprocess.Popen([str(args.python.resolve()),str(ROOT/'reranker/app.py')],
                env={**os.environ,'RERANKER_PORT':str(rp),'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1',
                     'LANGSMITH_TRACING':'false','LANGCHAIN_TRACING_V2':'false'},stdout=subprocess.DEVNULL)
            deadline=time.perf_counter()+40
            while True:
                try:
                    data['model']=json.loads(request(model_url,'/health'))
                    break
                except (OSError,ValueError):
                    if model.poll() is not None or time.perf_counter()>deadline:
                        raise RuntimeError('CPU reranker did not initialize')
                    time.sleep(.15)
            rust=subprocess.Popen([str(args.binary.resolve())],stdout=subprocess.DEVNULL,
                env={**os.environ,'INDEX_DIR':directory,'PORT':str(sp),'RERANK_URL':model_url+'/rerank'})
            ready(rust,base)
            for i in range(0,len(documents),500):
                request(base,'/documents',documents[i:i+500])
            assert query(base,'*',limit=1)['total']==5000
            data['ranking']={}
            for mode in ('bm25','hybrid'):
                rows,metrics=scoring(base,mode)
                data['ranking'][mode]={'rows':rows,**metrics}
            print({k:{x:v for x,v in m.items() if x!='rows'} for k,m in data['ranking'].items()},flush=True)
            data['k6']={mode:[] for mode in ('bm25','hybrid')}
            for _ in range(3):
                for mode in ('bm25','hybrid'):
                    data['k6'][mode].append(load(args.k6.resolve(),base,mode))
            data['p95_median_ms']={mode:statistics.median(r['p95_ms'] for r in runs)
                                  for mode,runs in data['k6'].items()}
            assert all(r['fallback']==0 for r in data['k6']['hybrid']), "unexpected fallback in steady-state load"
            stop(model)
            fallback=[]
            for case,baseline in zip(CASES,data['ranking']['bm25']['rows'],strict=True):
                start=time.perf_counter()
                result=query(base,case['q'],rank='hybrid',limit=5)
                ids=[h['id'] for h in result['hits']]
                assert ids==baseline['ids'], (case['q'],ids)
                assert result['ranking']==('bm25_fallback' if ids else 'bm25')
                fallback.append({'query':case['q'],'mode':result['ranking'],'matches_bm25':True,
                                 'ms':round(1000*(time.perf_counter()-start),3)})
            data['fallback']=fallback
        finally:
            stop(model)
            stop(rust)
    (ROOT/'docs/rerank-results.json').write_text(json.dumps(data,indent=2)+'\n',encoding='utf8')
    print({'p95_median_ms':data['p95_median_ms'],'fallback_verified':len(data['fallback']),
           'load':data['k6']},flush=True)


if __name__=='__main__':
    main()
