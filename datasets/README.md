# Terra research-math datasets

Both archives use gzipped UTF-8 JSONL with English user and assistant messages.

| Archive | Records | Contents |
| --- | ---: | --- |
| [terra-2000-train.jsonl.gz](terra-2000-train.jsonl.gz) | 11,041 | Student tasks and accepted solutions with IDs, method, and source metadata |
| [terra-2000-mixed.jsonl.gz](terra-2000-mixed.jsonl.gz) | 22,212 | All 11,041 solution rows and 11,171 review rows, labeled by `type` |

The assistant messages contain the published solution or the structured review result. Mathematical derivations written into the visible answer are included. The archives have no separate reasoning trace or summary field.

## Mixed dataset

- `type = "solution"` identifies a student task and its accepted solution. Each row preserves the original `id`, `messages`, and `meta` fields.
- `type = "review"` identifies an answer-review task. The `user` message preserves the original review API input, including the question, candidate answer, relevant native source text, and review instructions. The `assistant` message preserves the original response as JSON text with `status`, `reasons`, and `evidence_scope`.

The original run recorded 11,347 model reviews. This archive keeps all 10,911 original passes and the 260 original rejections that were upheld in an individual adjudication. The 176 excluded rows comprise 128 pre-repair reviews, 44 borderline or unresolved rejections, two incorrect rejections, and two original `needs_review` decisions. Revised solutions and readmissions are represented in the solution rows.

### Task distribution

| Method | Solution | Review passed | Review rejected | Total |
| --- | ---: | ---: | ---: | ---: |
| `local_proof` | 1,816 | 1,795 | 35 | 3,646 |
| `proof_completion` | 1,718 | 1,699 | 33 | 3,450 |
| `proof_repair` | 1,846 | 1,836 | 32 | 3,714 |
| `reading` | 1,953 | 1,939 | 27 | 3,919 |
| `reflection` | 1,873 | 1,847 | 37 | 3,757 |
| `exploration` | 1,835 | 1,795 | 96 | 3,726 |
| **Total** | **11,041** | **10,911** | **260** | **22,212** |

Solutions account for 49.7% of rows and reviews account for 50.3%. Passed verdicts make up 97.7% of the selected review rows. The solution method is recorded in `meta.method`, and the review method appears in the original prompt's `METHOD` line.

### Source coverage and message lengths

Both task types cover the same 1,992 distinct source units across 109 manuscripts and 93 result-family IDs. In the mixed archive, 18,698 rows come from subsection units and 3,514 from section units. The 10,911 original passing reviews correspond to candidate IDs also represented in the solution data. The archive contains a single collection with no predefined evaluation split.

| Type | User P50 | User P90 | Assistant P50 | Assistant P90 |
| --- | ---: | ---: | ---: | ---: |
| `solution` | 2,928 | 10,529 | 1,132 | 2,207 |
| `review` | 32,871 | 51,350 | 1,131 | 1,332 |

Lengths count Unicode characters in the decoded message content. Review messages account for about 88.5% of the combined user-message characters.

## Generation and selection

The source was the native TeX in [OpenAI Math revision `1581d4c`](https://github.com/openai/math/tree/1581d4cbdd69a0faf34b2089614fe2a814316a6a), under its [Apache-2.0 license](https://github.com/openai/math/blob/1581d4cbdd69a0faf34b2089614fe2a814316a6a/LICENSE). The dataset transforms that source into student tasks, answers, and model reviews. The [release recipe](../configs/generation/terra-2000/config.toml) uses the frozen manuscript manifest, subsection exclusions, shared prompt and construction checklist in the same directory.

| Setting | Release value |
| --- | --- |
| Input window | First 2,000 retained material units from the subsection splitter, ordered by manuscript ID and then by position in the manuscript |
| Supporting context | The enclosing section introduction when available and within 8,000 characters |
| Construction | One job per material unit and method, with up to one candidate per job |
| Methods | Local proof, proof completion, proof repair, reading QA, reflection, exploration |
| Online model calls | OpenAI Batch, `/v1/chat/completions`, `gpt-6.1-terra`, `reasoning_effort = "medium"`, and `max_completion_tokens = 32768` for both stages |
| Student input | Proof methods supply necessary premises in the task. Reading, reflection and exploration attach native source context. |

The generation wave creates 12,000 tasks. Empty construction results skip review. Candidates that pass schema and source checks go to a separate reviewer with their student-facing messages, focal material, and cited native ranges. The solution dataset combines 10,911 initially accepted examples with 128 revised examples that passed another review and two original examples readmitted after review errors were resolved.

Solution metadata records the source revision, source and family IDs, source and context ranges, evidence hashes, and method. Review decisions are model or follow-up assessments. Mathematical correctness and downstream training effectiveness require their own evaluation.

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

Both commands work offline and require no credentials. The preview should show 2,000 sources and 12,000 tasks. The prepared request files and run manifest carry the selected inputs and request parameters. The historical run used a separate shard controller for the same Batch endpoint. The bundled CLI manages new submissions and collections through the [Batch workflow](../oaimathdistill/README.md#openai-batch-api). Use the same config and output directory for subsequent commands. With the archived seeds supplied for comparison, the recipe reproduced all 12,000 historical generation request bodies. Six review request bodies, one per method, also matched when rebuilt from their saved candidates. New runs generate fresh prompt seeds and receive new model responses. The published archives preserve the exact released examples.

## Read the release

Use a gzip-aware JSONL reader, or decompress the file outside the tracked dataset directory:

```sh
gzip -dc datasets/terra-2000-train.jsonl.gz > terra-2000-train.jsonl
```

The released gzip SHA-256 is `cf421d09e1939ab7974455f0e98056f86980b952ba5b516fb891a951e9c4b0fb`. The decompressed JSONL SHA-256 is `445abba0f6f431f4eb7574c242574592807a72ecde0415181e6d02c54e2bba4c`.

To stream the mixed archive into message-only JSONL, run this from the repository root. Change `keep` to select one of the two task types.

```sh
python3 - <<'PYTHON' > terra-2000-messages.jsonl
import gzip
import json

keep = {"solution", "review"}
with gzip.open("datasets/terra-2000-mixed.jsonl.gz", "rt", encoding="utf-8") as source:
    for line in source:
        row = json.loads(line)
        if row["type"] in keep:
            print(json.dumps({"messages": row["messages"]}, ensure_ascii=False))
PYTHON
```

The mixed gzip SHA-256 is `36ff704fa499d73d6dd0467b9860596b27f818f1c34ee68f4de89f8e68ee7dfe`. The decompressed JSONL SHA-256 is `102517f4de323ce68a6e3a358b1f0112c69237a0d4f7a6905a3fa65ec374aad9`.
