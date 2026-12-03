# OAIMathDistill

An independent open source project that synthesizes training data from the public [OpenAI Math repository](https://github.com/openai/math) for supervised fine-tuning of open models' mathematical reasoning.

Distillation here means extracting training signal from released mathematical research through source-grounded synthesis and review. The [OpenAI mathematics release](https://openai.com/index/sharing-ai-progress-in-mathematics/) and [Mark Chen's post](https://x.com/markchen90/status/2107876922147668198) motivate this work. Whether the resulting data improves open models requires downstream evaluation.

## Capabilities

- Preserve native LaTeX sources with file hashes, catalogue status, result-family IDs, and revision metadata.
- Generate candidates through six configurable methods: local proof, proof completion, proof repair, reading, reflection, and exploration. Reading supports QA and connected explanations.
- Split native TeX into complete subsection units by default, retaining file/line provenance; accept supplied text or explicit line ranges.
- Apply pinned, editable exclusions for navigation-only and unavailable-listing units; optionally attach original introductory context and resolve literal reference links.
- Generate and review through an OpenAI-compatible Chat Completions API or the OpenAI Batch API. The online default is DeepSeek Flash with thinking enabled.
- Retain local call trajectories, intermediate results, checkpoints, and review evidence; export reviewed examples as `messages` with provenance and check metadata.
- Construct student tasks for use without search: include the actual required mathematical statements and conditions, keeping bibliography links in provenance rather than using them as missing premises.
- Extend methods and prompts without changing the shared runner. Every method may return no candidates when the source is unsuitable.

The upstream catalogue contains 730 research manuscripts with native LaTeX. The default source manifest selects 729; one manuscript is explicitly excluded because required native includes are missing. PDF processing is deferred. Lean sources remain available upstream; a formal-proof generation and checking pipeline is not implemented. Model review and structural checks do not provide an independent mathematical proof certificate. Training and downstream evaluation are future work.

## Get the sources

The upstream collection is a Git submodule pinned to [`3344da59991ed94f9ba711217b29c1d760badfa6`](https://github.com/openai/math/tree/3344da59991ed94f9ba711217b29c1d760badfa6). Its catalogue contains 730 manuscripts in 375 result families.

```sh
git clone --recurse-submodules https://github.com/bebetterest/OAIMathDistill.git
cd OAIMathDistill
```

For an existing checkout:

```sh
git submodule update --init math
```

## Quick start

Run from the project root with Python 3.11 or later. The Python code uses only the standard library; running it from the checkout requires no package installation.

Inspect the methods and preview the configured tasks without making model calls:

```sh
python3 -B -m oaimathdistill.generation list
python3 -B -m oaimathdistill.generation preview --summary
```

The [default configuration](configs/generation/default.toml) uses the official DeepSeek API at `https://api.deepseek.com`, model `deepseek-flash`, and thinking enabled with `reasoning_effort = "high"`. Provide `DEEPSEEK_API_KEY` through the environment. DeepSeek examples set `proxy_mode = "direct"` to bypass application HTTP proxies; OS VPN/TUN routing still applies. Use `"system"` to inherit proxy settings. Each HTTP request records its selected application route. The Python standard-library HTTP backend loads native TeX into the request, without an SDK or local model installation. Streaming preserves returned reasoning, final content, usage when supplied, and raw events. The output ceiling is 32,768 tokens including thinking; `timeout = 600` applies to blocking network operations rather than the entire request.

The default selects the first **1,000 retained material units** in manuscript-ID order and then within-paper order, using the pinned [native manuscript manifest](configs/sources/native-manuscripts.json) and [unit exclusions](configs/sources/native-unit-exclusions.json). Exclusions apply before the 1,000-unit window. Original section introductions are attached when available, and literal internal/bibliographic references receive source links. In `mode = "fragment"`, the API receives this selected text and configured context; it does not search files or retrieve linked literature. Tasks must supply any essential mathematical content or return no candidate when it is unavailable. All six methods run for each unit, allowing **at most one candidate per unit and method**: 6,000 construction jobs and up to 6,000 candidates. Up to **3 jobs run concurrently**. Each method uses one construction request followed by a separate review request per candidate; `proof_repair` constructs the flawed attempt and its diagnosis and repair together. Empty results skip review. This gives at most **12,000 HTTP model requests**, with **automatic retries disabled**. The count is not a monetary budget. Review uses the same model/settings in a fresh request. The default output is `runs/deepseek-api-first-1000`.

Generation and review see native material with original line numbers for accurate citations. Reading, reflection, and exploration attach the complete selected unit and configured introduction to the student by default, plus needed cited supporting passages. Proof methods keep premises in the generated instruction and do not automatically reveal the source proof. Outputs record the actual student-context ranges and hash.

Every new generation or review request includes a random 32-character hexadecimal `Random seed:` line. The seed is saved with the exact request, call trace, checkpoint, and candidate metadata. Completed steps keep their seeds on resume; an actual retry gets a new seed and retains earlier attempts. This prompt variation cue does not set the provider's numeric sampling seed. Inspect the preview and adjust the corpus offset/limit, methods, or backends before running:

```sh
python3 -B -m oaimathdistill.generation run --output runs/my-first-generation
python3 -B -m oaimathdistill.generation export runs/my-first-generation
```

Call records default to `run.artifacts = "compact"`: after a call finishes or fails, its original files are losslessly compressed into one `artifacts.zip`. Byte-identical files share a payload, and each logical file has a verified SHA-256 hash. Raw events, returned reasoning, errors, requests, seeds, and source metadata remain available. Checkpoints reference the saved response instead of copying it, and the runner does not write a redundant `generated.json`. Use `artifact ATTEMPT_DIRECTORY` to list retained files or append a logical filename such as `events.jsonl` to print its original bytes. `compact RUN_DIRECTORY` converts finished older calls without invoking a model; unfinished calls are skipped and active run locks are respected. Set `run.artifacts = "files"` for loose-file output.

The default sets `run.stop_after_failures = 3`: after three consecutive execution failures it stops scheduling new jobs and waits for already-dispatched jobs, including their reviews, to finish. Completed checkpoints and unstarted work are retained for inspection. Explicit interruption still cancels active calls. Empty results and model-review rejections do not count as execution failures. Set this option to `0` to disable the guard. The guard is not a token or monetary limit.

Use `--config` to choose another TOML file. The [direct-text example](configs/generation/chat-fragment.example.toml) runs the same online pipeline on a supplied fragment. For asynchronous generation, use [the Batch example](configs/generation/batch.example.toml) and the [Batch workflow](oaimathdistill/README.md#openai-batch-api). Both paths use the same construction and review checks and produce the same export format.

The [package guide](oaimathdistill/README.md#mathematical-data-generation) documents inputs, methods, editable prompts, review, trajectories, and resumption.

The [Terra datasets](datasets/README.md) include 11,041 solution examples and a mixed archive with those solutions and 11,171 review examples. The release guide records the task distribution, source revision, Batch settings, and offline reproduction steps.

To preserve available native source files as separate text bundles:

```sh
python3 -B -m oaimathdistill.extract_sources \
  --source-root math \
  --output-dir data/extracted/native-text \
  --extract-text
```

Use a fresh output directory. Omit `--extract-text` for a source inventory without exporting file contents. PDF paths are retained as catalogue metadata; PDF files are not read or converted.

Run the offline software checks:

```sh
python3 -B -m unittest discover -s tests -v
```

## Repository layout

| Path | Purpose |
| --- | --- |
| `math/` | Original research collection at the pinned upstream revision. |
| `oaimathdistill/` | Native-source extraction, generation, review, and export code, with its usage guide. |
| `configs/generation/` | Editable Chat Completions and OpenAI Batch configurations. |
| `datasets/` | Published training data with its release recipe and provenance guide. |
| `tests/` | Offline regression and integration checks using fixtures. |

Published releases are tracked under `datasets/`. Local run outputs, execution logs, trajectories, process notes, and backups are kept outside version control.

## License and attribution

Project code and original documentation are licensed under [Apache-2.0](LICENSE). The upstream collection retains its own license and attribution. Dataset releases must document their source licenses and transformations.

This is an independent project. It is not affiliated with OpenAI.
