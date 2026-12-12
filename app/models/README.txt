Local model weights go here. This folder is git-ignored.

The deployed system does NOT read this folder. The inference task pulls its
weights from S3 at startup -- see services/model_fetcher/ and scripts/seed.py.

You only need anything here for the GPU compose profile:

    docker compose --profile gpu up --build

which expects the model at ./models/model. For everything else, see
../../CONTRIBUTING.md -- the mock engine needs no weights at all, and the
Ollama path keeps its own models elsewhere.
