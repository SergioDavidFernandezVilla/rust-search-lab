import http from 'k6/http';
import {check} from 'k6';
import exec from 'k6/execution';
const values = JSON.parse(open('./judgments.json'));
export const options = {
  scenarios: {search: {executor:'constant-vus', vus:20, duration:'12s', gracefulStop:'5s'}},
  thresholds: {checks:['rate==1'], http_req_failed:['rate==0']},
  summaryTrendStats: ['med','p(95)','p(99)'],
};
export default function () {
  const query=values[exec.scenario.iterationInTest % values.length].q;
  const response=http.get(`${__ENV.BASE_URL}/search?limit=5&q=${encodeURIComponent(query)}`,
    {tags:{name:'GET /search'},timeout:'5s'});
  check(response,{'search returned hits': r=>r.status===200 && r.json().hits.length>0});
}
export function handleSummary(data) {return {stdout: JSON.stringify(data)};}
