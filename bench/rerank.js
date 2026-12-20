import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const cases = JSON.parse(open('./heldout-rerank.json'));
const fallback = new Counter('fallback_responses');
export const options = {
  scenarios: { comparison: { executor: 'constant-vus', vus: 2, duration: '10s', gracefulStop: '3s' } },
  thresholds: { checks: ['rate==1'], http_req_failed: ['rate==0'] },
  summaryTrendStats: ['med', 'p(95)', 'p(99)'],
};

export default function () {
  const {q} = cases[exec.scenario.iterationInTest % cases.length];
  const res = http.get(`${__ENV.BASE_URL}/search?rank=${__ENV.RANK}&q=${encodeURIComponent(q)}&limit=5`,
    {timeout:'3s',tags:{name:'GET /search'}});
  const body = res.status===200 ? res.json() : null;
  fallback.add(body?.ranking==='bm25_fallback' ? 1 : 0);
  check(res, {'query returned a ranked response': () => body && Array.isArray(body.hits) &&
    (__ENV.RANK==='bm25' ? body.ranking==='bm25' : ['hybrid','bm25_fallback'].includes(body.ranking))});
}

export function handleSummary(data) {return {stdout: JSON.stringify(data)};}
