# Knowledge base embeddings

Knowledge base (KB) chunks and retrieval queries are embedded by a provider
picked per KB (`knowledge_base.embedding_config`). Every provider is cut to
768 dims and L2-normalised, so one `halfvec(768)` column and HNSW index
serve all KBs. Code: `app/services/embeddings/`.

| `provider` | `model` | Status |
|---|---|---|
| `aws_bedrock` | `amazon.titan-embed-text-v2:0` | **Default** for new KBs |
| `azure_openai` | Azure deployment name (`text-embedding-3-large`) | Legacy: KBs created before the move to Bedrock |
| `openai` | OpenAI model id | Not used |

Titan V2 returns 256/512/1024 dims; we request 1024 and cut to 768 (it scores
as well as the full 1024 on NY driver queries). It embeds one text per
request, so a batch goes out as parallel requests (max 8 at once). Document
embeds retry throttling and 5xx; query embeds never retry, because they sit on
the voice latency budget and fail open.

## Configuration (dynamic config: Redis → env → default)

| Key | Default | Meaning |
|---|---|---|
| `KB_BEDROCK_REGION` | `ap-south-1` | bedrock-runtime region |
| `KB_BEDROCK_API_KEY` | empty | Optional Bedrock API key, sent as a bearer token. Leave empty in prod |

**Auth.** With `KB_BEDROCK_API_KEY` empty, requests are signed (SigV4) with
the pod's AWS credential chain. That is workload identity over OIDC: EKS
IRSA / Pod Identity, or GKE federated through `AWS_ROLE_ARN` +
`AWS_WEB_IDENTITY_TOKEN_FILE` (cluster setup: [`BEDROCK_OIDC.md`](./BEDROCK_OIDC.md)).
Embeddings share the LLM's process-wide session, so the role credentials are
resolved once per process. Set the key only for local and dev runs. The role
needs just:

```json
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "bedrock:InvokeModel",
  "Resource": "arn:aws:bedrock:ap-south-1::foundation-model/amazon.titan-embed-text-v2:0"}]}
```

With no credentials at all, ingestion marks the document ERROR and queries
fail open, both with "No AWS credentials … configure workload identity (OIDC)
for the pod, or set KB_BEDROCK_API_KEY". Secret config values and botocore
request headers are never logged.

## Rules

- **The model is frozen per KB.** It is stored at creation, and an unknown
  provider or unsupported model gets a 400 there. Changing the default never
  reinterprets existing KBs.
- **A template's KBs must share one model.** Vectors aren't comparable across
  models. Retrieval refuses a mixed set: the tool and auto-retrieve paths log
  an error and answer without KB context, rather than return wrong chunks.
  The check is on the model alone (`openai` and `azure_openai` serving
  `text-embedding-3-large` are compatible). Deleted KBs are skipped.
- **Voice calls warm the query path at call start** (`auto_retrieve` and
  `tool` modes): one throwaway query embed sets up the client, credentials and
  TLS, so the first real query doesn't pay for them (≈330 ms cold vs ≈90 ms
  warmed, measured locally).
- `auto` mode on a small KB resolves to `full_injection`, which uses no
  embeddings. Such KBs keep working even while their provider is down.

## Moving a legacy Azure KB to Bedrock

Chunk text is already in `kb_chunk`, so nothing needs re-uploading. A plain
resync is not enough on its own: ingestion skips chunks whose text hash is
unchanged, and their Azure vectors would stay. Per KB:

```sql
UPDATE knowledge_base
   SET embedding_config = '{"provider": "aws_bedrock", "model": "amazon.titan-embed-text-v2:0", "dimensions": 768}'
 WHERE id = '<kb_id>';
UPDATE kb_chunk SET content_hash = '' WHERE kb_id = '<kb_id>';
```

Then re-sync every document of the KB, including ERROR ones (for example
documents that failed with an Azure 401):
`POST /agent/voice/breeze-buddy/knowledge-bases/{kb_id}/documents/{document_id}/sync`.
Until a document finishes, vector retrieval on that KB compares Titan queries
against Azure vectors, so do it in a quiet window. Full-injection KBs are
unaffected. Verify with
`SELECT embedding_config->>'provider', count(*) FROM knowledge_base GROUP BY 1`.

## Cost

Titan V2 costs about $0.02 per 1M input tokens. A query is about 15 tokens
(1M queries ≈ $0.30); a 95-chunk FAQ KB is about 7K tokens (≈ $0.0002).

## Local development

The KB tables (migration `047_knowledge_base.sql`) need the pgvector extension
(≥ 0.7, for `halfvec`) and `pg_trgm`. Homebrew's `pgvector` bottle targets
only the `/opt/homebrew` Postgres builds. For the Intel (`/usr/local`)
Postgres, build from source as x86_64:

```bash
git clone --depth 1 --branch v0.8.0 https://github.com/pgvector/pgvector.git
cd pgvector && arch -x86_64 make PG_CONFIG=/usr/local/bin/pg_config OPTFLAGS="" \
  && arch -x86_64 make install PG_CONFIG=/usr/local/bin/pg_config
psql -d <db> -f app/database/migrations/047_knowledge_base.sql
```
