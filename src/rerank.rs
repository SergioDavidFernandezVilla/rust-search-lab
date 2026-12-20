use reqwest::{Url, blocking::Client};
use serde::{Deserialize, Serialize};
use std::{collections::HashMap, io::Read, time::Duration};

#[derive(Serialize)]
pub struct Candidate {
    pub id: String,
    pub title: String,
    pub body: String,
}
#[derive(Serialize)]
struct Request<'a> {
    query: &'a str,
    candidates: &'a [Candidate],
}
#[derive(Deserialize)]
struct Ranked {
    id: String,
    score: f32,
}
#[derive(Deserialize)]
struct Reply {
    ranked: Vec<Ranked>,
}
pub struct Reranker {
    endpoint: Url,
    http: Client,
}
impl Reranker {
    pub fn new(endpoint: String) -> Result<Self, Box<dyn std::error::Error>> {
        let endpoint = Url::parse(&endpoint)?;
        if endpoint.scheme() != "http"
            || endpoint.host_str() != Some("127.0.0.1")
            || endpoint.path() != "/rerank"
            || !endpoint.username().is_empty()
            || endpoint.password().is_some()
            || endpoint.query().is_some()
            || endpoint.fragment().is_some()
        {
            return Err("RERANK_URL must be http://127.0.0.1:<port>/rerank".into());
        }
        let http = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_millis(120))
            .timeout(Duration::from_millis(650))
            .build()?;
        Ok(Self { endpoint, http })
    }
    pub fn rank(
        &self,
        query: &str,
        candidates: &[Candidate],
    ) -> Option<HashMap<String, (usize, f32)>> {
        let response = self
            .http
            .post(self.endpoint.clone())
            .json(&Request { query, candidates })
            .send()
            .ok()?
            .error_for_status()
            .ok()?;
        let reply: Reply = serde_json::from_reader(response.take(16 * 1024)).ok()?;
        verify(reply, candidates)
    }
}
fn verify(reply: Reply, candidates: &[Candidate]) -> Option<HashMap<String, (usize, f32)>> {
    if reply.ranked.len() != candidates.len() {
        return None;
    }
    let mut resolved = HashMap::new();
    for (index, row) in reply.ranked.into_iter().enumerate() {
        if !row.score.is_finite()
            || !candidates.iter().any(|x| x.id == row.id)
            || resolved.insert(row.id, (index, row.score)).is_some()
        {
            return None;
        }
    }
    Some(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_duplicate_or_unknown_candidates() {
        let candidates = ["a", "b"].map(|id| Candidate {
            id: id.into(),
            title: String::new(),
            body: String::new(),
        });
        for bad in ["a", "other"] {
            let reply = Reply {
                ranked: vec![
                    Ranked {
                        id: "a".into(),
                        score: 1.0,
                    },
                    Ranked {
                        id: bad.into(),
                        score: 0.0,
                    },
                ],
            };
            assert!(verify(reply, &candidates).is_none());
        }
    }
}
