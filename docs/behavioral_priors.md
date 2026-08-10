# Behavioral Priors Extraction

`behavioral_priors.py` extracts empirical behavioral priors from GitHub Archive data using the DeployStega feature pipeline. The generated `behavioral_priors.json` artifact is used by downstream trace generation and evaluation runs.

## Assumptions

- Run from the DeployStega repository root.
- Feature extractors are loaded from `features/behavioral/`.
- The extraction environment has access to the Hugging Face `datasets` package and GitHub Archive data.

## Run

```bash
export DEPLOYSTEGA_HF_DATASET_REVISION='replace-with-exact-40-character-dataset-commit'
python behavioral_priors.py
```

The script writes the output path configured by `config.py` as `OUTPUT_JSON_PATH`.

## Notes

- This extraction can be long-running for large GitHub Archive samples.
- Keep generated checkpoints and local scratch files out of version control.
- The committed `behavioral_priors.json` is the canonical priors artifact used by the current repository scripts.
- The artifact contains summary statistics and bounded `sample_values` arrays;
  it is not a lossless release of every raw timing or session-length value.
- The extractor refuses a moving dataset revision and writes the exact dataset
  name/revision into artifact metadata. Record the extraction commit and output
  SHA-256 in the research-run manifest as well.
