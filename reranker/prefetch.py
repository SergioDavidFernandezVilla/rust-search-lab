"""Download only the pinned public model and tokenizer files before going offline."""
from huggingface_hub import snapshot_download

from app import MODEL, REVISION

if __name__ == "__main__":
    snapshot_download(repo_id=MODEL, revision=REVISION, max_workers=1,
                      allow_patterns=["*.json", "vocab.txt", "model.safetensors"])
