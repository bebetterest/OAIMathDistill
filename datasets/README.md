# Terra research-math training dataset

[terra-2000-train.jsonl.gz](terra-2000-train.jsonl.gz) contains 11,041 English supervised fine-tuning examples. Each decompressed JSON line has an ID, a user/assistant `messages` pair, and source and method metadata. The assistant message contains the published answer, including any mathematical derivation written into it. This release has no separate reasoning trace or summary field.

## Generation and selection

The source was the native TeX in [OpenAI Math revision `1581d4c`](https://github.com/openai/math/tree/1581d4cbdd69a0faf34b2089614fe2a814316a6a). The [release recipe](../configs/generation/terra-2000/config.toml) uses the frozen manuscript manifest, subsection exclusions, shared prompt and construction checklist in the same directory.

| Setting | Release value |
| --- | --- |
| Input window | First 2,000 retained subsections, in manuscript-ID and then document order, from 109 manuscripts |
| Supporting context | The enclosing section introduction when available and within 8,000 characters |
| Construction | One job per subsection and method, with up to one candidate per job |
| Methods | Local proof, proof completion, proof repair, reading QA, reflection, exploration |
| Online model calls | OpenAI Batch, `/v1/chat/completions`, `gpt-6.1-terra`, `reasoning_effort = "medium"`, and `max_completion_tokens = 32768` for both stages |
| Student input | Proof methods supply necessary premises in the task. Reading, reflection and exploration attach native source context. |

The generation wave creates 12,000 tasks. Empty construction results skip review. Candidates that pass schema and source checks go to a separate reviewer with their student-facing messages, focal material, and cited native ranges. The release combines 10,911 initially accepted examples with 128 revised examples that passed another review and two original examples readmitted after review errors were resolved.

The artifact records the source revision, source and family IDs, subsection and context ranges, evidence hashes, and method. Review decisions are semantic checks. They do not certify mathematical proofs or training effectiveness.

## Reproduce the workflow

In a fresh checkout, initialize `math` and select the release revision before preparing requests. The main project's default source configuration can use a newer upstream revision.

```sh
git submodule update --init math
git -C math checkout --detach 1581d4cbdd69a0faf34b2089614fe2a814316a6a

python3 -B -m oaimathdistill.generation preview \
  --config configs/generation/terra-2000/config.toml --summary

python3 -B -m oaimathdistill.generation batch prepare \
  --config configs/generation/terra-2000/config.toml \
  --output runs/terra-2000-reproduction
```

Both commands work offline and require no credentials. The preview should show 2,000 sources and 12,000 tasks. The prepared request files and run manifest carry the selected inputs and request parameters. The historical run used a separate shard controller for the same Batch endpoint. The bundled CLI manages new submissions and collections through the [Batch workflow](../oaimathdistill/README.md#openai-batch-api). Use the same config and output directory for subsequent commands. With the archived seeds supplied for comparison, the recipe reproduced all 12,000 historical generation request bodies. Six review request bodies, one per method, also matched when rebuilt from their saved candidates. New runs generate fresh prompt seeds and receive new model responses. The published archive preserves the exact released examples and their case-by-case curation.

## Read the release

Use a gzip-aware JSONL reader, or decompress the file outside the tracked dataset directory:

```sh
gzip -dc datasets/terra-2000-train.jsonl.gz > terra-2000-train.jsonl
```

The released gzip SHA-256 is `cf421d09e1939ab7974455f0e98056f86980b952ba5b516fb891a951e9c4b0fb`. The decompressed JSONL SHA-256 is `445abba0f6f431f4eb7574c242574592807a72ecde0415181e6d02c54e2bba4c`.
