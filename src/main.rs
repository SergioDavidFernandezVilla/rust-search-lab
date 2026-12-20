use axum::{
    Json, Router,
    extract::{Query, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, put},
};
use serde::{Deserialize, Serialize};
use std::{
    collections::HashSet,
    path::Path,
    sync::{Arc, Mutex},
};
use tantivy::{
    Index, IndexReader, IndexWriter, ReloadPolicy, TantivyDocument, Term,
    collector::{Count, TopDocs},
    directory::MmapDirectory,
    doc,
    query::{BooleanQuery, Occur, QueryParser, TermQuery},
    schema::{Field, IndexRecordOption, STORED, STRING, Schema, TEXT, Value},
};

mod rerank;

const SAFE_ID: usize = 80;
const CANDIDATES: usize = 12;

#[derive(Serialize, Deserialize)]
struct Entry {
    id: String,
    title: String,
    body: String,
    category: String,
}
#[derive(Serialize)]
struct Hit {
    id: String,
    title: String,
    category: String,
    score: f32,
    #[serde(skip_serializing_if = "Option::is_none")]
    rerank_score: Option<f32>,
}
#[derive(Serialize)]
struct Results {
    total: usize,
    ranking: &'static str,
    hits: Vec<Hit>,
}
#[derive(Serialize)]
struct Accepted {
    committed: usize,
}
#[derive(Deserialize)]
struct Search {
    q: String,
    category: Option<String>,
    limit: Option<usize>,
    offset: Option<usize>,
    rank: Option<String>,
}

struct AppError(StatusCode, &'static str);
impl AppError {
    fn bad(message: &'static str) -> Self {
        Self(StatusCode::BAD_REQUEST, message)
    }
    fn internal(error: impl std::fmt::Display) -> Self {
        eprintln!("Search service error: {error}");
        Self(StatusCode::INTERNAL_SERVER_ERROR, "index operation failed")
    }
}
impl IntoResponse for AppError {
    fn into_response(self) -> Response {
        (self.0, self.1).into_response()
    }
}

struct Engine {
    index: Index,
    reader: IndexReader,
    writer: Mutex<IndexWriter>,
    id: Field,
    title: Field,
    body: Field,
    category: Field,
    reranker: Option<rerank::Reranker>,
}
impl Engine {
    fn open(path: &Path) -> Result<Self, Box<dyn std::error::Error>> {
        let mut fields = Schema::builder();
        let id = fields.add_text_field("id", STRING | STORED);
        let title = fields.add_text_field("title", TEXT | STORED);
        let body = fields.add_text_field("body", TEXT | STORED);
        let category = fields.add_text_field("category", STRING | STORED);
        std::fs::create_dir_all(path)?;
        let index = Index::open_or_create(MmapDirectory::open(path)?, fields.build())?;
        let reader = index
            .reader_builder()
            .reload_policy(ReloadPolicy::Manual)
            .try_into()?;
        let writer = Mutex::new(index.writer_with_num_threads(1, 20_000_000)?);
        Ok(Self {
            index,
            reader,
            writer,
            id,
            title,
            body,
            category,
            reranker: None,
        })
    }
    fn upsert(&self, entries: Vec<Entry>) -> Result<Accepted, AppError> {
        let mut ids = HashSet::new();
        if entries.is_empty()
            || entries.len() > 1000
            || entries.iter().any(|entry| {
                !token(&entry.id)
                    || !ids.insert(&entry.id)
                    || !token(&entry.category)
                    || entry.title.trim().is_empty()
                    || entry.title.len() > 256
                    || entry.body.trim().is_empty()
                    || entry.body.len() > 12_000
            })
        {
            return Err(AppError::bad(
                "invalid batch: 1 to 1000 valid documents with distinct IDs",
            ));
        }
        let mut writer = self.writer.lock().map_err(AppError::internal)?;
        for entry in &entries {
            writer.delete_term(Term::from_field_text(self.id, &entry.id));
            if let Err(err) = writer.add_document(doc!(
                self.id=>entry.id.as_str(), self.title=>entry.title.as_str(),
                self.body=>entry.body.as_str(), self.category=>entry.category.as_str()
            )) {
                writer.rollback().map_err(AppError::internal)?;
                return Err(AppError::internal(err));
            }
        }
        if let Err(err) = writer.commit() {
            writer.rollback().map_err(AppError::internal)?;
            return Err(AppError::internal(err));
        }
        self.reader.reload().map_err(AppError::internal)?;
        Ok(Accepted {
            committed: entries.len(),
        })
    }
    fn search(&self, params: Search) -> Result<Results, AppError> {
        let limit = params.limit.unwrap_or(10);
        let offset = params.offset.unwrap_or(0);
        let hybrid = match params.rank.as_deref() {
            None | Some("bm25") => false,
            Some("hybrid") => true,
            _ => return Err(AppError::bad("rank must be bm25 or hybrid")),
        };
        if hybrid && offset.saturating_add(limit) > CANDIDATES {
            return Err(AppError::bad(
                "hybrid results are limited to the first 12 hits",
            ));
        }
        if params.q.trim().is_empty()
            || params.q.len() > 256
            || !(1..=50).contains(&limit)
            || offset > 1000
            || params.category.as_deref().is_some_and(|c| !token(c))
        {
            return Err(AppError::bad("invalid query, category, limit or offset"));
        }
        let mut parser = QueryParser::for_index(&self.index, vec![self.title, self.body]);
        parser.set_field_boost(self.title, 2.0);
        let parsed = parser
            .parse_query(&params.q)
            .map_err(|_| AppError::bad("invalid query syntax"))?;
        let query: Box<dyn tantivy::query::Query> = if let Some(category) = params.category {
            let filter = TermQuery::new(
                Term::from_field_text(self.category, &category),
                IndexRecordOption::Basic,
            );
            Box::new(BooleanQuery::new(vec![
                (Occur::Must, parsed),
                (Occur::Must, Box::new(filter)),
            ]))
        } else {
            parsed
        };
        let reader = self.reader.searcher();
        let (ranked, total) = reader
            .search(
                &query,
                &(
                    TopDocs::with_limit(if hybrid { CANDIDATES } else { limit })
                        .and_offset(if hybrid { 0 } else { offset }),
                    Count,
                ),
            )
            .map_err(AppError::internal)?;
        let mut hits = Vec::new();
        let mut candidates = Vec::new();
        for (score, address) in ranked {
            let doc: TantivyDocument = reader.doc(address).map_err(AppError::internal)?;
            let get = |field| {
                doc.get_first(field)
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_owned()
            };
            if hybrid && self.reranker.is_some() {
                candidates.push(rerank::Candidate {
                    id: get(self.id),
                    title: get(self.title),
                    body: get(self.body).chars().take(1200).collect(),
                });
            }
            hits.push(Hit {
                id: get(self.id),
                title: get(self.title),
                category: get(self.category),
                score,
                rerank_score: None,
            });
        }
        let ranking = if !hybrid || hits.is_empty() {
            "bm25"
        } else if let Some(order) = self
            .reranker
            .as_ref()
            .and_then(|service| service.rank(&params.q, &candidates))
        {
            hits.sort_by_key(|hit| order[&hit.id].0);
            for hit in &mut hits {
                hit.rerank_score = Some(order[&hit.id].1);
            }
            "hybrid"
        } else {
            "bm25_fallback"
        };
        if hybrid {
            hits = hits.into_iter().skip(offset).take(limit).collect();
        }
        Ok(Results {
            total,
            ranking,
            hits,
        })
    }
}
fn token(value: &str) -> bool {
    (1..=SAFE_ID).contains(&value.len())
        && value
            .bytes()
            .all(|v| v.is_ascii_alphanumeric() || v == b'-' || v == b'_')
}
async fn query(
    State(engine): State<Arc<Engine>>,
    Query(params): Query<Search>,
) -> Result<Json<Results>, AppError> {
    tokio::task::spawn_blocking(move || engine.search(params).map(Json))
        .await
        .map_err(AppError::internal)?
}
async fn index(
    State(engine): State<Arc<Engine>>,
    Json(entries): Json<Vec<Entry>>,
) -> Result<Json<Accepted>, AppError> {
    tokio::task::spawn_blocking(move || engine.upsert(entries).map(Json))
        .await
        .map_err(AppError::internal)?
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let directory = std::env::var("INDEX_DIR").unwrap_or_else(|_| "index-v2".to_string());
    let port = std::env::var("PORT")
        .unwrap_or_else(|_| "18769".to_string())
        .parse::<u16>()?;
    let mut engine = Engine::open(Path::new(&directory))?;
    if let Ok(endpoint) = std::env::var("RERANK_URL") {
        engine.reranker = Some(
            tokio::task::spawn_blocking(move || {
                rerank::Reranker::new(endpoint)
                    .map_err(|error| std::io::Error::other(error.to_string()))
            })
            .await??,
        );
    }
    let engine = Arc::new(engine);
    let app = Router::new()
        .route("/health", get(|| async { "ok" }))
        .route("/search", get(query))
        .route("/documents", put(index))
        .with_state(engine);
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", port)).await?;
    println!("Listening on http://{}", listener.local_addr()?);
    axum::serve(listener, app).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn entry(id: &str, title: &str, category: &str) -> Entry {
        Entry {
            id: id.into(),
            title: title.into(),
            body: "A local reference".into(),
            category: category.into(),
        }
    }
    fn params(q: &str) -> Search {
        Search {
            q: q.into(),
            category: None,
            limit: None,
            offset: None,
            rank: None,
        }
    }
    #[test]
    fn upsert_and_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let changes = Engine::open(dir.path()).unwrap();
        assert!(
            changes
                .upsert(vec![entry("one", "oldtoken", "guide")])
                .is_ok()
        );
        assert!(
            changes
                .upsert(vec![entry("one", "newtoken", "guide")])
                .is_ok()
        );
        assert_eq!(changes.search(params("oldtoken")).ok().unwrap().total, 0);
        drop(changes);
        let reopened = Engine::open(dir.path()).unwrap();
        let hits = reopened.search(params("newtoken")).ok().unwrap().hits;
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].id, "one");
    }
    #[test]
    fn validate_batch_and_filter() {
        let dir = tempfile::tempdir().unwrap();
        let engine = Engine::open(dir.path()).unwrap();
        assert!(
            engine
                .upsert(vec![
                    entry("same", "marker", "guide"),
                    entry("same", "marker", "faq")
                ])
                .is_err()
        );
        assert_eq!(engine.search(params("marker")).ok().unwrap().total, 0);
        assert!(
            engine
                .upsert(vec![
                    entry("one", "marker", "guide"),
                    entry("two", "marker", "faq")
                ])
                .is_ok()
        );
        let mut q = params("marker");
        q.category = Some("faq".into());
        let hits = engine.search(q).ok().unwrap().hits;
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].id, "two");
    }
}
