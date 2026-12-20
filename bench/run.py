"""Synthetic relevance, k6 and forced-restart checks on an isolated local index."""
import argparse
import json
import math
import os
import re
import socket
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError, HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT=Path(__file__).resolve().parents[1]
HERE=Path(__file__).resolve().parent
CORPUS=json.loads((HERE/'corpus.json').read_text(encoding='utf8'))
JUDGMENTS=json.loads((HERE/'judgments.json').read_text(encoding='utf8'))
CLOCK=time.perf_counter


def request(base, path, body=None):
    req=Request(base+path, None if body is None else json.dumps(body).encode(),
                headers={'Content-Type':'application/json'} if body is not None else {},
                method='PUT' if body is not None else 'GET')
    with urlopen(req,timeout=20) as response:
        data=response.read()
    return data.decode() if path=='/health' else json.loads(data)


def query(base, q, **kwargs):
    return request(base,'/search?'+urlencode({'q':q,**kwargs}))


def start(binary, directory, port):
    return subprocess.Popen([str(binary)],stdout=subprocess.DEVNULL,
                            env={**os.environ,'INDEX_DIR':str(directory),'PORT':str(port)})


def ready(process, base):
    stop=CLOCK()+20
    while CLOCK()<stop and process.poll() is None:
        try:
            if request(base,'/health')=='ok':
                return
        except (URLError, OSError):
            time.sleep(.02)
    raise RuntimeError('Local search API failed to start')


def stop(process):
    if process and process.poll() is None:
        process.kill()
        process.wait(timeout=10)


def evaluate(found, grades):
    ordered=[grades.get(doc,0) for doc in found]
    ideal=sorted(grades.values(),reverse=True)
    def dcg(values):
        return sum((2**grade-1)/math.log2(i+2) for i,grade in enumerate(values[:5]))
    return dict(ndcg5=dcg(ordered)/dcg(ideal),recall5=sum(bool(v) for v in ordered[:5])/len(grades),
                reciprocal_rank5=next((1/(i+1) for i,v in enumerate(ordered[:5]) if v),0))


def baseline(rows,q):
    tokens=set(re.findall(r'\w+',q.lower()))
    scored=[]
    for row in rows:
        count=len(tokens & set(re.findall(r'\w+',(row['title']+' '+row['body']).lower())))
        if count: scored.append((-count,row['id']))
    return [key for _,key in sorted(scored)[:5]]


def load(k6,base):
    output=subprocess.check_output([str(k6),'run','--quiet','--env','BASE_URL='+base,
                                    str(HERE/'search.js')],text=True,timeout=35)
    m=json.loads(output)['metrics']
    return dict(rps=round(m['http_reqs']['values']['rate'],2),requests=m['http_reqs']['values']['count'],
                ms={key:round(value,3) for key,value in m['http_req_duration']['values'].items()},
                passed_checks=m['checks']['values']['passes'])


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--k6',type=Path,required=True)
    p.add_argument('--binary',type=Path,default=ROOT/'target/release'/('rust-search-lab.exe' if os.name=='nt' else 'rust-search-lab'))
    args=p.parse_args()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    filler=[dict(id=f'noise-{i:04}',category='catalog',title=f'Inventory entry {i}',
                 body=f'Warehouse part inventory row {i}. Delivery records contain tray counts and operator schedules.')
            for i in range(5000-len(CORPUS))]
    docs=CORPUS+filler
    report=dict(documents=len(docs),curated_documents=len(CORPUS),queries=len(JUDGMENTS),k6_virtual_users=20,
                k6_seconds_per_run=12,ranking=[])
    process=None
    with tempfile.TemporaryDirectory(prefix='search-lab-',dir=ROOT/'target') as directory:
        try:
            process=start(args.binary.resolve(),directory,port)
            ready(process,base)
            for i in range(0,len(docs),500):
                chunk=docs[i:i+500]
                assert request(base,'/documents',chunk)['committed']==len(chunk)
            assert query(base,'*',limit=1)['total']==5000
            assert query(base,'latency',category='catalog')['total']==0
            try:
                query(base,'latency',limit=51)
                raise AssertionError('Expected HTTP 400')
            except HTTPError as error:
                assert error.code==400
            for case in JUDGMENTS:
                ranked=[h['id'] for h in query(base,case['q'],limit=5)['hits']]
                simple=baseline(docs,case['q'])
                report['ranking'].append(dict(query=case['q'],bm25=ranked,distinct_terms=simple,
                    bm25_metrics=evaluate(ranked,case['grades']),distinct_terms_metrics=evaluate(simple,case['grades'])))
            report['relevance']={scorer:{metric:statistics.mean(r[scorer+'_metrics'][metric] for r in report['ranking'])
                                for metric in ('ndcg5','recall5','reciprocal_rank5')}
                                for scorer in ('bm25','distinct_terms')}
            print(json.dumps(report['relevance']),flush=True)
            for case in JUDGMENTS:
                query(base,case['q'],limit=5)
            report['k6']=[load(args.k6.resolve(),base) for _ in range(3)]
            print(json.dumps(report['k6']),flush=True)
            report['recovery']=[]
            sentinel=dict(id='restart-proof',category='guide',title='firstmarker',body='Committed restart proof')
            assert request(base,'/documents',[sentinel])['committed']==1
            previous='firstmarker'
            for current in ('mercurymarker','venusmarker','marsmarker'):
                sentinel['title']=current
                assert request(base,'/documents',[sentinel])['committed']==1
                stop(process)
                started=CLOCK()
                process=start(args.binary.resolve(),directory,port)
                ready(process,base)
                assert query(base,'*',limit=1)['total']==5001
                hits=query(base,current)['hits']
                assert len(hits)==1 and hits[0]['id']=='restart-proof'
                assert query(base,previous)['total']==0
                report['recovery'].append(dict(restart_to_verified_ms=round(1000*(CLOCK()-started),2),
                    visible_count=5001,latest_commit=True,stale_version_removed=True))
                previous=current
        finally:
            stop(process)
    (ROOT/'docs/results.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf8')
    print(json.dumps(report['recovery']))


if __name__=='__main__':
    main()
