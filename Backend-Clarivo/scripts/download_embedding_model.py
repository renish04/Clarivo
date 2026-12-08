"""Provision the local embedding model once, before starting the backend.

Run with the backend virtual environment: python scripts/download_embedding_model.py
Requires working Hugging Face access during setup; runtime embedding is offline.
"""

from pathlib import Path

from fastembed import TextEmbedding
from huggingface_hub import snapshot_download


MODEL_DIR = Path(__file__).resolve().parent.parent / "models" / "bge-small-en-v1.5"
MODEL_REVISION = "aa8f8b060edb00e03bfdd08813a2949946c8ba55"


def main():
    snapshot_download(
        repo_id="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision=MODEL_REVISION,
        local_dir=str(MODEL_DIR),
        allow_patterns=[
            "model_optimized.onnx",
            "config.json",
            "tokenizer.json",
            "tokenizer_config.json",
            "special_tokens_map.json",
        ],
    )
    model = TextEmbedding(
        "BAAI/bge-small-en-v1.5",
        specific_model_path=str(MODEL_DIR),
        cache_dir=str(MODEL_DIR),
        local_files_only=True,
    )
    vector = next(model.embed(["Clarivo local model validation"]))
    if len(vector) != 384:
        raise ValueError(f"Expected 384 embedding dimensions, got {len(vector)}")
    print(f"Local embedding model ready: {MODEL_DIR}")


if __name__ == "__main__":
    main()
