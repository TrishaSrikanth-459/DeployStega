# Behavioral Priors Extraction

`behavioral_priors.py` extracts empirical behavioral priors from GitHub Archive data using the DeployStega feature pipeline. The generated `behavioral_priors.json` artifact is used by downstream trace generation and evaluation runs.

## Assumptions

- Run from the DeployStega repository root.
- Feature extractors are loaded from `features/behavioral/`.
- The extraction environment has access to the Hugging Face `datasets` package and GitHub Archive data.

## Run

```bash
python behavioral_priors.py
```

The script writes the output path configured by `config.py` as `OUTPUT_JSON_PATH`.

## Notes

- This extraction can be long-running for large GitHub Archive samples.
- Keep generated checkpoints and local scratch files out of version control.
- The committed `behavioral_priors.json` is the canonical priors artifact used by the current repository scripts.
