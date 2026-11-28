# Configuration and AI providers

Get a key from [Google AI Studio](https://aistudio.google.com/apikey), add it to a local `.env` file (copy [`.env.example`](../.env.example) first: `cp .env.example .env`), and **save the file**:

```dotenv
GEMINI_API_KEY=your-key-here
GEMINI_CHAT_MODEL=gemini-3.5-flash-lite
GEMINI_EMBEDDING_MODEL=gemini-embedding-001
GEMINI_EMBEDDING_DIMENSIONS=768
```

**Why Flash-Lite:** during a paced probe on 2026-11-13, `gemini-3.5-flash-lite` (and `gemini-3.1-flash-lite`) returned valid structured annotations on every attempt in ~1.5–3 s, while `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.5-flash` and `gemini-flash-latest` mostly failed with 503 high demand, 504 deadline or 429. Capacity changes over time; set `GEMINI_CHAT_MODEL` to a full Flash model if you prefer it and it is responsive. Changing the model triggers reannotation on the next ingestion.

These are the configured defaults; only the key is required. `GOOGLE_API_KEY` is accepted as an alias. Keys are server-side only; never put one in client JavaScript or shared messages. The real `.env` is Git-ignored and private. Environment variables override its values.

Restart the API with `./run.sh start` (stop the old process first). Then click **Re-index now** on the Ask page or, from a second terminal, run:

```sh
./run.sh gemini-demo
```

This **live-only** check refuses offline mode, re-indexes `sample_repo`, verifies actual stored vectors/source, asks three semantic questions through the API, and writes its results to `reports/gemini-live.json` (git-ignored). The [last recorded live run](verification/gemini-live.json) is kept in `docs/`. A missing/invalid key or exhausted quota is reported as a blocker, never presented as a live success.

Gemini uses the official `google-genai` SDK for structured English annotations, intent routing and source-cited answers. Embeddings use `RETRIEVAL_DOCUMENT` for the three annotations and `RETRIEVAL_QUERY` for questions. Reduced embeddings are normalized. The embedding model is intentionally restricted to `gemini-embedding-001`: Embedding 2 has different task/aggregation semantics and is not interchangeable with this adapter.

| Saved key state | Selected provider |
| --- | --- |
| Nonblank `GEMINI_API_KEY`, otherwise `GOOGLE_API_KEY` | **Gemini**, even if an OpenAI key is also set |
| No Gemini key, nonblank `OPENAI_API_KEY` | OpenAI (`gpt-4o-mini` + `text-embedding-3-small`, 1536 dimensions) |
| No provider keys | Clearly labeled **offline test mode**, static summaries/token-hash vectors |
| Selected provider fails/refuses/is out of quota | Explicit error; **no silent provider/mock fallback**, previous code snapshot preserved |
| Gemini chat model overloaded (503/504/429) **while answering a question** | Short retries, then `GEMINI_FALLBACK_CHAT_MODELS` (same provider, default `gemini-3.1-flash-lite`). The answer notice names the backup. Ingestion never switches models. |

**Free-tier caveats:** [Google's pricing](https://ai.google.dev/gemini-api/docs/pricing) lists free tiers for Flash and Gemini Embedding, but availability and [RPM/TPM/daily limits](https://ai.google.dev/gemini-api/docs/rate-limits) depend on the project and region. This app cannot determine your billing tier or guarantee zero charges for a paid project. It does not enable billing or fall back to paid models.

**Speed and pacing:** `GEMINI_CHAT_REQUESTS_PER_MINUTE=10` and `GEMINI_EMBEDDING_REQUESTS_PER_MINUTE=100` are rolling per-model windows within each process, so a question's route + explanation calls start immediately instead of waiting a fixed gap (the former 7 s spacing is now the optional `GEMINI_REQUEST_INTERVAL_SECONDS=0`). The question embedding runs concurrently with routing. Ingestion annotates up to `INGESTION_CONCURRENCY=4` functions in parallel, still bounded by the chat limit. Question calls use a 20 s per-attempt timeout with two quick attempts (`GEMINI_INTERACTIVE_TIMEOUT_SECONDS`); ingestion keeps patient 75 s × 5-attempt retries. Measured on 2026-11-13: questions took ~13–28 s end to end (two Flash-Lite calls of ~2–11 s each, plus 503 retries when Google was busy); the 12-function sample uploaded and ingested in ~75 s. Remaining latency is Google response time/capacity, not app waits. At 10 requests/minute, ingestion is ~6 s per function at best; raise the RPM settings only if your project's limits are higher. This is not a distributed quota controller.

**Privacy:** ingestion sends selected function source/module/class context to the selected provider. Questions and retrieved source are sent for explanation. Google may use **free-tier content to improve products**, per its [terms](https://ai.google.dev/gemini-api/terms); do not submit sensitive/proprietary source without reviewing those terms. The dashboard confirms external-provider ingestion/reindexing.

Provider/model/dimension/prompt/parser changes trigger reannotation on the next ingestion. A changed key alone does not. `--force` intentionally regenerates the same profile. Gemini chat models must support structured JSON; model retirement/access errors are explicit.

**Offline mode does not validate semantic relevance.** Its router uses keywords and vectors use token hashing. The live report above, rather than an offline screenshot or mocked test, records whether real Gemini was exercised. Current live activation still requires a saved API key.
