"""Loopback-only CPU cross-encoder service. It does not call remote inference."""
import os
from contextlib import asynccontextmanager
from threading import BoundedSemaphore

import torch
from fastapi import FastAPI, HTTPException
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field
from transformers import AutoModelForSequenceClassification, AutoTokenizer

MODEL = "cross-encoder/ms-marco-MiniLM-L6-v2"
REVISION = "233902d25c440f23af6f7d6e94d2946bac0bee0a"
slots = BoundedSemaphore(2)


class Candidate(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(max_length=1200)


class RerankRequest(BaseModel):
    query: str = Field(min_length=1, max_length=256)
    candidates: list[Candidate] = Field(min_length=1, max_length=12)


def build_chain():
    torch.set_num_threads(1)
    tokenizer = AutoTokenizer.from_pretrained(MODEL, revision=REVISION, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        MODEL, revision=REVISION, local_files_only=True, use_safetensors=True
    ).eval()

    def tokenize(req: RerankRequest):
        passages = [f"{row.title}. {row.body}" for row in req.candidates]
        inputs = tokenizer([req.query]*len(passages), passages,
                           truncation=True, max_length=256, padding=True, return_tensors="pt")
        return [row.id for row in req.candidates], inputs

    def rank(pair):
        ids, inputs = pair
        with torch.inference_mode():
            scores = model(**inputs).logits.flatten().tolist()
        ranked = sorted(zip(ids, scores, strict=True), key=lambda row: -row[1])
        return {"ranked": [{"id": key, "score": score} for key, score in ranked]}

    return RunnableLambda(tokenize) | RunnableLambda(rank)


@asynccontextmanager
async def lifespan(service: FastAPI):
    service.state.chain = build_chain()
    yield


app = FastAPI(title="Local search cross-encoder", lifespan=lifespan)


@app.get("/health")
def health():
    return {"model": MODEL, "revision": REVISION, "device": "cpu"}


@app.post("/rerank")
def rerank(request: RerankRequest):
    if len({row.id for row in request.candidates}) != len(request.candidates):
        raise HTTPException(400, "Candidate IDs must be unique.")
    if not slots.acquire(blocking=False):
        raise HTTPException(503, "Reranker is busy.")
    try:
        return app.state.chain.invoke(request)
    finally:
        slots.release()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("RERANKER_PORT", "18770")),
                log_level="warning", access_log=False)
